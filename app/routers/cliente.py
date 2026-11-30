from datetime import time
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.config import (
    DIAS_UTEIS,
    HORARIOS_ATENDIMENTO,
    INTERVALO_ATUALIZACAO_COBRANCA_SEGUNDOS,
    PRAZO_PAGAMENTO_HORAS,
    settings,
)
from app.core.ids import inteiro_positivo, ler_inteiro, ler_opcao
from app.core.templating import moeda, resumo_corrija, templates, titulo_do_resumo_de_erros
from app.db.session import get_db
from app.models.usuario import TipoUsuario, Usuario
from app.routers.auth import agora_local, agora_utc, erros_por_campo, get_usuario_por_tipo
from app.schemas.cliente import PerfilClienteAtualizacao
from app.schemas.paciente import PacienteDados
from app.services import (
    cliente_service,
    contratacao_service,
    especialidade_service,
    funcionario_service,
    inicio_cliente_service,
    paciente_service,
    pagamento_service,
    plano_service,
)

router = APIRouter(tags=["cliente"])

somente_cliente = get_usuario_por_tipo(TipoUsuario.CLIENTE)

TEMPLATE_PERFIL = "cliente/perfil.html"
TEMPLATE_PACIENTES = "cliente/pacientes.html"
TEMPLATE_PACIENTE_FORM = "cliente/paciente_form.html"
TEMPLATE_ESPECIALIDADES = "cliente/especialidades.html"
TEMPLATE_PROFISSIONAIS = "cliente/profissionais.html"
TEMPLATE_CONTRATAR = "cliente/contratar.html"
TEMPLATE_RESUMO = "cliente/contratar_resumo.html"
TEMPLATE_PLANO = "cliente/plano.html"
TEMPLATE_PAGAMENTO = "cliente/pagamento.html"
TEMPLATE_COBRANCA = "cliente/cobranca.html"
TEMPLATE_RENOVAR = "cliente/renovar.html"
MODO_EDITAR = "1"

DURACAO_PADRAO = "mensal"
MSG_REVISE = "Revise os campos destacados antes de continuar."
MSG_CONFLITO_CONFIRMACAO = (
    "Enquanto você revisava, alguns horários foram reservados para outro atendido. "
    "Nada foi contratado: escolha outro dia ou horário."
)

MSGS_DADO_EM_USO = {
    "email": "Este e-mail já está em uso por outra conta.",
    "cpf": "Este CPF já está cadastrado em outra conta.",
}
# Ordem dos campos no formulário: o resumo de erros no topo segue a mesma ordem
ROTULOS_CAMPOS_PERFIL = {"nome": "Nome completo", "email": "E-mail", "telefone": "Telefone com DDD", "cpf": "CPF"}
ROTULOS_CAMPOS_PACIENTE = {"nome": "Nome completo", "data_nascimento": "Data de nascimento"}
MENSAGENS_PACIENTES = {
    "cadastrado": "Atendido cadastrado com sucesso.",
    "atualizado": "Dados do atendido atualizados.",
}


def _redirecionar(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


# --- RF02: perfil do Cliente ---------------------------------------------------------------------

@router.get("/perfil")
def perfil(request: Request, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)):
    cliente = cliente_service.obter_cliente(db, usuario)
    dados = {"nome": usuario.nome, "email": usuario.email, "telefone": cliente.telefone or "", "cpf": cliente.cpf or ""}
    contexto = {
        "usuario": usuario, "dados": dados, "erros": {}, "sucesso": request.query_params.get("ok") == "1",
        "rotulos": ROTULOS_CAMPOS_PERFIL, "dados_faltando": cliente_service.texto_dados_faltando(cliente.telefone, cliente.cpf),
    }
    return templates.TemplateResponse(request, TEMPLATE_PERFIL, contexto)


@router.post("/perfil")
def atualizar_perfil(
    request: Request,
    nome: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
    telefone: Annotated[str, Form()] = "",
    cpf: Annotated[str, Form()] = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    dados_form = {"nome": nome, "email": email, "telefone": telefone, "cpf": cpf}
    try:
        dados = PerfilClienteAtualizacao(**dados_form)
        cliente_service.atualizar_perfil(db, usuario, dados)
    except ValidationError as exc:
        erros = erros_por_campo(exc.errors())
        # Checar duplicidade mesmo com erro de validação, senão um CPF inválido esconde o e-mail repetido
        em_uso = cliente_service.campos_em_uso(db, usuario.id, email, cpf)
    except cliente_service.DadosEmUso as exc:
        erros, em_uso = {}, exc.campos
    else:
        return _redirecionar("/perfil?ok=1")
    for campo in em_uso:
        erros.setdefault(campo, MSGS_DADO_EM_USO[campo])
    contexto = {
        "usuario": usuario, "dados": dados_form, "erros": erros, "rotulos": ROTULOS_CAMPOS_PERFIL,
        "titulo_erros": resumo_corrija(len(erros), "Nada foi salvo."),
    }
    return templates.TemplateResponse(request, TEMPLATE_PERFIL, contexto, status_code=status.HTTP_400_BAD_REQUEST)


# --- RF03: pacientes do Cliente ------------------------------------------------------------------

def _buscar_paciente_ou_404(db: Session, paciente_id: int, usuario: Usuario):
    try:
        return paciente_service.buscar_do_cliente(db, paciente_id, usuario.id)
    except paciente_service.PacienteNaoEncontrado:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Atendido não encontrado.") from None


def _form_paciente(request: Request, usuario: Usuario, dados: dict, erros: dict, paciente=None, status_code=200):
    contexto = {
        "usuario": usuario, "dados": dados, "erros": erros, "paciente": paciente,
        "hoje": agora_local().date().isoformat(),
        "rotulos": ROTULOS_CAMPOS_PACIENTE,
        "titulo_erros": titulo_do_resumo_de_erros(len(erros), paciente is not None) if erros else None,
    }
    return templates.TemplateResponse(request, TEMPLATE_PACIENTE_FORM, contexto, status_code=status_code)


def _salvar_paciente(request, usuario, db, nome, data_nascimento, paciente=None):
    dados_form = {"nome": nome, "data_nascimento": data_nascimento}
    hoje = agora_local().date()
    try:
        dados = PacienteDados(**dados_form)
        if paciente is None:
            paciente_service.cadastrar(db, usuario.id, dados, hoje)
        else:
            paciente_service.atualizar(db, paciente.id, usuario.id, dados, hoje)
    except ValidationError as exc:
        erros = erros_por_campo(exc.errors())
    except paciente_service.DataNascimentoInvalida as exc:
        erros = {"data_nascimento": str(exc)}
    else:
        return _redirecionar(f"/pacientes?ok={'cadastrado' if paciente is None else 'atualizado'}")
    return _form_paciente(request, usuario, dados_form, erros, paciente, status.HTTP_400_BAD_REQUEST)


@router.get("/pacientes")
def listar_pacientes(request: Request, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)):
    contexto = {
        "usuario": usuario,
        "atendidos": inicio_cliente_service.atendidos_com_planos(db, usuario.id, agora_local()),
        "sucesso": MENSAGENS_PACIENTES.get(request.query_params.get("ok")),
    }
    return templates.TemplateResponse(request, TEMPLATE_PACIENTES, contexto)


@router.get("/pacientes/novo")
def novo_paciente_form(request: Request, usuario: Usuario = Depends(somente_cliente)):
    return _form_paciente(request, usuario, {}, {})


@router.post("/pacientes/novo")
def cadastrar_paciente(
    request: Request,
    nome: Annotated[str, Form()] = "",
    data_nascimento: Annotated[str, Form()] = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    return _salvar_paciente(request, usuario, db, nome, data_nascimento)


@router.get("/pacientes/{paciente_id}/editar")
def editar_paciente_form(
    request: Request, paciente_id: str, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)
):
    numero = inteiro_positivo(paciente_id)
    if numero is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Atendido não encontrado.")
    paciente = _buscar_paciente_ou_404(db, numero, usuario)
    dados = {"nome": paciente.nome, "data_nascimento": paciente.data_nascimento.isoformat()}
    return _form_paciente(request, usuario, dados, {}, paciente)


@router.post("/pacientes/{paciente_id}/editar")
def editar_paciente(
    request: Request,
    paciente_id: int,
    nome: Annotated[str, Form()] = "",
    data_nascimento: Annotated[str, Form()] = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    paciente = _buscar_paciente_ou_404(db, paciente_id, usuario)
    return _salvar_paciente(request, usuario, db, nome, data_nascimento, paciente)


# --- RF04: especialidades e profissionais --------------------------------------------------------

def _atendido_da_url(request: Request, db: Session, usuario: Usuario):
    # Só pré-seleciona: o POST da contratação continua lendo e conferindo o atendido do formulário
    texto = request.query_params.get("atendido")
    if texto is None:
        return None
    try:
        return paciente_service.buscar_pelo_parametro(db, texto, usuario.id)
    except paciente_service.PacienteNaoEncontrado:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Atendido não encontrado.") from None


@router.get("/especialidades")
def listar_especialidades(request: Request, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)):
    atendido = _atendido_da_url(request, db, usuario)
    contexto = {
        "usuario": usuario,
        "especialidades": funcionario_service.listar_especialidades_com_ativos(db),
        "tem_atendido": atendido is not None or bool(paciente_service.listar_do_cliente(db, usuario.id)),
        "atendido": atendido,
    }
    return templates.TemplateResponse(request, TEMPLATE_ESPECIALIDADES, contexto)


@router.get("/especialidades/{especialidade_id}/profissionais")
def listar_profissionais(
    request: Request, especialidade_id: int, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)
):
    atendido = _atendido_da_url(request, db, usuario)
    try:
        especialidade = especialidade_service.buscar(db, especialidade_id)
    except especialidade_service.EspecialidadeNaoEncontrada:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Especialidade não encontrada.") from None
    contexto = {
        "usuario": usuario,
        "especialidade": especialidade,
        "profissionais": funcionario_service.perfis_ativos_da_especialidade(db, especialidade_id),
        "tem_atendido": atendido is not None or bool(paciente_service.listar_do_cliente(db, usuario.id)),
        "atendido": atendido,
    }
    return templates.TemplateResponse(request, TEMPLATE_PROFISSIONAIS, contexto)


# --- RF05: contratação de plano (até a simulação) ------------------------------------------------

def _profissional_ativo_ou_404(db: Session, funcionario_id: int):
    try:
        plano_service.buscar_funcionario_ativo(db, funcionario_id)
    except plano_service.ProfissionalIndisponivel:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profissional não encontrado.") from None
    return funcionario_service.buscar(db, funcionario_id)


def _duracao_ou_padrao(duracao: str | None) -> str:
    return duracao if duracao in plano_service.JANELA_POR_DURACAO else DURACAO_PADRAO


def _tela_contratacao(
    request, usuario, db, profissional, dados, erros=None, conflitos=(), erro=None, status_code=200, renovacao=None,
    url_renovacao=None,
):
    duracao = _duracao_ou_padrao(dados.get("duracao"))
    contexto = {
        "renovacao": renovacao,
        "url_renovacao": url_renovacao,
        "prazo_horas": PRAZO_PAGAMENTO_HORAS,
        "usuario": usuario,
        "profissional": profissional,
        "perfil_profissional": funcionario_service.perfil_publico(profissional.usuario, profissional.funcionario),
        # Renovação: o atendido é o do plano anterior, fixo; o POST ainda confere o dono pelo paciente_id
        "pacientes": [renovacao.paciente] if renovacao else paciente_service.listar_do_cliente(db, usuario.id),
        "pedir_cpf": cliente_service.obter_cliente(db, usuario).cpf is None,
        "livres": plano_service.disponibilidade_semanal(db, profissional.usuario.id, duracao, agora_local()), # verificar os horários disponíveis no banco
        "dias_uteis": DIAS_UTEIS,
        "horarios": HORARIOS_ATENDIMENTO,
        "dados": {**dados, "duracao": duracao},
        "erros": erros or {},
        "conflitos": conflitos,
        "erro": erro,
    }
    return templates.TemplateResponse(request, TEMPLATE_CONTRATAR, contexto, status_code=status_code)


@router.get("/contratar/{funcionario_id}") #função que não monta diretamente todo o html, apenas recebe a solicitação e o _tela_contratação é quem prepara a tela
def contratar_form(
    request: Request,
    funcionario_id: int,
    paciente_id: str = "",
    frequencia_semanal: str = "1",
    duracao: str = DURACAO_PADRAO,
    celula: Annotated[list[str], Query()] = [],
    observacao: str = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    profissional = _profissional_ativo_ou_404(db, funcionario_id) #contém um objeto com os dados do profissional, usuário e especialidade
    atendido = _atendido_da_url(request, db, usuario)
    dados = {
        "paciente_id": paciente_id or (str(atendido.id) if atendido else ""), "frequencia_semanal": frequencia_semanal,
        "duracao": duracao, "celulas": celula, "observacao": observacao,
    }
    return _tela_contratacao(request, usuario, db, profissional, dados)


@router.get("/contratar/{funcionario_id}/disponibilidade")
def disponibilidade(
    funcionario_id: int,
    duracao: str = DURACAO_PADRAO,
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    _profissional_ativo_ou_404(db, funcionario_id)
    try:
        livres = plano_service.disponibilidade_semanal(db, funcionario_id, duracao, agora_local())
    except plano_service.PlanoInvalido as exc:
        return JSONResponse({"erro": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)
    return {"duracao": duracao, "livres": {str(dia): horas for dia, horas in livres.items()}}


def _ler_horario(horario: str) -> time:
    try:
        lido = time.fromisoformat(horario)
    except ValueError:
        raise plano_service.HorarioInvalido("Horário inválido.") from None
    if lido.tzinfo is not None:  # time.fromisoformat aceita "14:00+05:00"; com fuso a simulação quebrava (500)
        raise plano_service.HorarioInvalido("Horário inválido.")
    return lido


@router.get("/contratar/{funcionario_id}/simulacao")
def simulacao(
    funcionario_id: int,
    dias: Annotated[list[str], Query()] = [],
    horario: str = "",
    frequencia: str = "",
    duracao: str = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    _profissional_ativo_ou_404(db, funcionario_id)
    try:
        dias_lidos = [ler_inteiro(dia) for dia in dias]
        if None in dias_lidos:
            raise plano_service.DiasSemanaInvalidos("Dia da semana inválido.")
        vezes = ler_inteiro(frequencia)
        if vezes is None:
            raise plano_service.FrequenciaInvalida(contratacao_service.MSG_FREQUENCIA)
        sim = plano_service.simular_plano(
            db, funcionario_id, dias_lidos, _ler_horario(horario), vezes, duracao,
            agora_local(),
        )
    except plano_service.PlanoInvalido as exc:
        return JSONResponse({"erro": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)
    return {
        "quantidade": sim.quantidade,
        "valor_sessao": moeda(sim.valor_sessao),
        "valor_bruto": moeda(sim.valor_bruto),
        "desconto_percentual": sim.desconto_percentual,
        "valor_desconto": moeda(sim.valor_desconto),
        "valor_total": moeda(sim.valor_total),
        "data_inicio": sim.data_inicio.strftime("%d/%m/%Y"),
        "data_fim": sim.data_fim.strftime("%d/%m/%Y"),
        "feriados_pulados": [
            {"data": dia.strftime("%d/%m/%Y"), "nome": plano_service.nome_do_feriado(dia)}
            for dia in sim.feriados_pulados
        ],
        "conflitos": [data_hora.strftime("%d/%m/%Y às %H:%M") for data_hora in sim.conflitos],
    }


def _paciente_do_formulario(db: Session, paciente_id: str, usuario: Usuario):
    if not paciente_id.strip():
        return None
    numero = inteiro_positivo(paciente_id.strip())
    if numero is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Atendido não encontrado.")
    return _buscar_paciente_ou_404(db, numero, usuario)


@router.post("/contratar/{funcionario_id}")
def contratar_resumo( # é o que monta a página de revisão após selecionar os detelhes do plano
    request: Request,
    funcionario_id: int,
    paciente_id: Annotated[str, Form()] = "",
    frequencia_semanal: Annotated[str, Form()] = "",
    duracao: Annotated[str, Form()] = "",
    celula: Annotated[list[str], Form()] = [],
    observacao: Annotated[str, Form()] = "",
    cpf: Annotated[str, Form()] = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    profissional = _profissional_ativo_ou_404(db, funcionario_id)
    paciente = _paciente_do_formulario(db, paciente_id, usuario)

    dados = {
        "paciente_id": paciente_id, "frequencia_semanal": frequencia_semanal, "duracao": duracao,
        "celulas": celula, "observacao": observacao, "cpf": cpf,
    }
    agora = agora_local()
    try:
        resumo = contratacao_service.preparar_resumo(
            db, cliente_service.obter_cliente(db, usuario), funcionario_id, paciente, celula,
            frequencia_semanal, duracao, observacao, cpf, agora,
        )
    except contratacao_service.ContratacaoInvalida as exc:
        status_code = status.HTTP_409_CONFLICT if exc.conflitos else status.HTTP_400_BAD_REQUEST
        return _tela_contratacao(
            request, usuario, db, profissional, dados, exc.erros, exc.conflitos, MSG_REVISE, status_code
        )
    parametros = [(campo, dados[campo]) for campo in ("paciente_id", "frequencia_semanal", "duracao", "observacao")]
    parametros += [("celula", c) for c in celula]
    contexto = {
        **_contexto_revisao(funcionario_id, resumo, parametros),
        "usuario": usuario,
        "campos_confirmacao": parametros,
        "prazo": contratacao_service.texto_prazo_pagamento(
            agora_utc().replace(tzinfo=None), resumo.simulacao.data_inicio, None, agora
        ),
    }
    return templates.TemplateResponse(request, TEMPLATE_RESUMO, contexto)


def _contexto_revisao(funcionario_id: int, resumo, parametros: list[tuple[str, str]]) -> dict:
    return {
        "resumo": resumo,
        "feriados": [(dia, plano_service.nome_do_feriado(dia)) for dia in resumo.simulacao.feriados_pulados],
        "url_editar": f"/contratar/{funcionario_id}?" + urlencode(parametros),
        "url_confirmar": f"/contratar/{funcionario_id}/confirmar",
        "prazo_horas": PRAZO_PAGAMENTO_HORAS,
    }


@router.post("/contratar/{funcionario_id}/confirmar")
def contratar_confirmar(
    request: Request,
    funcionario_id: int,
    paciente_id: Annotated[str, Form()] = "",
    frequencia_semanal: Annotated[str, Form()] = "",
    duracao: Annotated[str, Form()] = "",
    celula: Annotated[list[str], Form()] = [],
    observacao: Annotated[str, Form()] = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    profissional = _profissional_ativo_ou_404(db, funcionario_id)
    paciente = _paciente_do_formulario(db, paciente_id, usuario)
    try:
        plano, _ = contratacao_service.confirmar_plano(
            db, cliente_service.obter_cliente(db, usuario), funcionario_id, paciente, celula,
            frequencia_semanal, duracao, observacao, agora_local(), agora_utc().replace(tzinfo=None),
        )
    except contratacao_service.ContratacaoInvalida as exc:
        dados = {
            "paciente_id": paciente_id, "frequencia_semanal": frequencia_semanal, "duracao": duracao,
            "celulas": celula, "observacao": observacao,
        }
        if exc.conflitos:
            resumo = contratacao_service.resumo_em_conflito(
                db, funcionario_id, paciente, celula, frequencia_semanal, duracao, observacao, agora_local()
            )
            if resumo is not None:
                # Volta ao passo 2 com atendido, frequência, duração e observação; os horários são escolhidos de novo
                parametros = [(c, dados[c]) for c in ("paciente_id", "frequencia_semanal", "duracao", "observacao")]
                contexto = {
                    **_contexto_revisao(funcionario_id, resumo, parametros),
                    "usuario": usuario, "conflito": True, "conflitos": exc.conflitos,
                }
                return templates.TemplateResponse(request, TEMPLATE_RESUMO, contexto, status_code=status.HTTP_409_CONFLICT)
            return _tela_contratacao(
                request, usuario, db, profissional, dados, exc.erros, exc.conflitos, MSG_CONFLITO_CONFIRMACAO,
                status.HTTP_409_CONFLICT,
            )
        return _tela_contratacao(
            request, usuario, db, profissional, dados, exc.erros, (), MSG_REVISE, status.HTTP_400_BAD_REQUEST
        )
    return _redirecionar(f"/planos/{plano.id}")


# --- Plano contratado e renovação (RF05 / HU07) --------------------------------------------------

def _tela_plano(request, usuario, detalhe, erro=None, status_code=200, db=None):
    pagamento = pagamento_service.buscar_pagamento(db, detalhe.plano.id) if db is not None else None
    agora = agora_local()
    contexto = {
        "usuario": usuario, "detalhe": detalhe, "erro": erro, "pagamento": pagamento,
        "rotulos_forma": pagamento_service.ROTULOS_FORMA,
        "confirmado_em": pagamento_service.data_confirmacao_local(pagamento),
        "prazo": contratacao_service.texto_prazo_pagamento(
            detalhe.plano.criado_em, detalhe.plano.data_inicio, pagamento.forma_pagamento if pagamento else None, agora
        ),
        "proxima": contratacao_service.texto_sessao(detalhe.proxima) if detalhe.proxima else None,
    }
    return templates.TemplateResponse(request, TEMPLATE_PLANO, contexto, status_code=status_code)


def _detalhe_plano_ou_404(db: Session, usuario: Usuario, plano_id: int, agora):
    try:
        return contratacao_service.detalhar_plano(db, usuario.id, plano_id, agora)
    except contratacao_service.PlanoNaoEncontrado:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plano não encontrado.") from None


@router.get("/planos/{plano_id}")
def ver_plano(request: Request, plano_id: int, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)):
    return _tela_plano(request, usuario, _detalhe_plano_ou_404(db, usuario, plano_id, agora_local()), db=db)


@router.get("/planos/{plano_id}/renovar")
def renovar_plano(
    request: Request,
    plano_id: str,
    profissional: str = "",
    editar: str = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    numero = inteiro_positivo(plano_id)
    if numero is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plano não encontrado.")
    escolhido = ler_inteiro(profissional)
    agora = agora_local()
    try:
        renovacao = contratacao_service.preparar_renovacao(db, usuario.id, numero, agora, escolhido)
    except (contratacao_service.PlanoNaoEncontrado, contratacao_service.RenovacaoIndisponivel):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plano não encontrado.") from None

    url_renovacao = f"/planos/{numero}/renovar" + (f"?profissional={escolhido}" if escolhido is not None else "")
    parametros = ([("profissional", escolhido)] if escolhido is not None else []) + [("editar", MODO_EDITAR)]
    if ler_opcao(editar, (MODO_EDITAR,), "") == MODO_EDITAR and renovacao.profissional is not None:
        return _tela_contratacao(
            request, usuario, db, renovacao.profissional, renovacao.dados, renovacao=renovacao,
            url_renovacao=url_renovacao,
        )
    contexto = {
        "usuario": usuario, "renovacao": renovacao, "prazo_horas": PRAZO_PAGAMENTO_HORAS,
        "url_editar": f"/planos/{numero}/renovar?" + urlencode(parametros),
        "prazo": contratacao_service.texto_prazo_pagamento(
            agora_utc().replace(tzinfo=None), renovacao.simulacao.data_inicio, None, agora
        ) if renovacao.simulacao else None,
    }
    return templates.TemplateResponse(request, TEMPLATE_RENOVAR, contexto)


# --- RF06: pagamento do plano --------------------------------------------------------------------

def _tela_escolha_pagamento(request, usuario, detalhe, agora, erro=None, forma="", status_code=200):
    contexto = {
        "usuario": usuario, "detalhe": detalhe, "erro": erro, "dados": {"forma": forma}, "erros": {},
        "prazo": contratacao_service.texto_prazo_pagamento(detalhe.plano.criado_em, detalhe.plano.data_inicio, None, agora),
    }
    return templates.TemplateResponse(request, TEMPLATE_PAGAMENTO, contexto, status_code=status_code)


def _plano_nao_pagavel(request, usuario, db, plano_id, agora, mensagem):
    detalhe = _detalhe_plano_ou_404(db, usuario, plano_id, agora)
    return _tela_plano(request, usuario, detalhe, mensagem, status.HTTP_409_CONFLICT, db)


@router.get("/planos/{plano_id}/pagamento")
def escolher_pagamento(
    request: Request, plano_id: int, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)
):
    agora = agora_local()
    detalhe = _detalhe_plano_ou_404(db, usuario, plano_id, agora)
    if pagamento_service.buscar_pagamento(db, plano_id) is not None:
        return _redirecionar(f"/planos/{plano_id}/cobranca")
    try:
        pagamento_service.verificar_pagavel(db, detalhe.plano, agora)
    except pagamento_service.PagamentoIndisponivel as exc:
        return _tela_plano(request, usuario, detalhe, str(exc), status.HTTP_409_CONFLICT, db)
    return _tela_escolha_pagamento(request, usuario, detalhe, agora)


@router.post("/planos/{plano_id}/pagamento")
def gerar_cobranca(
    request: Request,
    plano_id: int,
    forma: Annotated[str, Form()] = "",
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    agora = agora_local()
    try:
        pagamento_service.iniciar_pagamento(db, usuario, plano_id, forma, agora)
    except contratacao_service.PlanoNaoEncontrado:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plano não encontrado.") from None
    except pagamento_service.PagamentoIndisponivel as exc:
        return _plano_nao_pagavel(request, usuario, db, plano_id, agora, str(exc))
    except pagamento_service.FormaPagamentoInvalida as exc:
        detalhe = _detalhe_plano_ou_404(db, usuario, plano_id, agora)
        return _tela_escolha_pagamento(request, usuario, detalhe, agora, str(exc), forma, status.HTTP_400_BAD_REQUEST)
    except pagamento_service.CobrancaNaoGerada as exc:
        detalhe = _detalhe_plano_ou_404(db, usuario, plano_id, agora)
        return _tela_escolha_pagamento(
            request, usuario, detalhe, agora, str(exc), forma, status.HTTP_503_SERVICE_UNAVAILABLE
        )
    return _redirecionar(f"/planos/{plano_id}/cobranca")


@router.get("/planos/{plano_id}/cobranca")
def ver_cobranca(
    request: Request,
    plano_id: int,
    tarefas: BackgroundTasks,
    usuario: Usuario = Depends(somente_cliente),
    db: Session = Depends(get_db),
):
    agora = agora_local()
    try:
        tela = pagamento_service.montar_tela_cobranca(
            db, usuario.id, plano_id, agora, agora_utc().replace(tzinfo=None), tarefas
        )
    except contratacao_service.PlanoNaoEncontrado:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plano não encontrado.") from None
    if tela is None:
        return _redirecionar(f"/planos/{plano_id}/pagamento")
    detalhe = _detalhe_plano_ou_404(db, usuario, plano_id, agora)
    contexto = {
        "usuario": usuario, "detalhe": detalhe, "tela": tela, "rotulos_forma": pagamento_service.ROTULOS_FORMA,
        "confirmado_em": pagamento_service.data_confirmacao_local(tela.pagamento),
        "intervalo_atualizacao": INTERVALO_ATUALIZACAO_COBRANCA_SEGUNDOS,
        "simulacao_habilitada": settings.SIMULACAO_PAGAMENTO_HABILITADA,
        "prazo": contratacao_service.texto_prazo_pagamento(
            tela.plano.criado_em, tela.plano.data_inicio, tela.pagamento.forma_pagamento, agora
        ),
    }
    return templates.TemplateResponse(request, TEMPLATE_COBRANCA, contexto)


def _simulacao_habilitada() -> None:
    if not settings.SIMULACAO_PAGAMENTO_HABILITADA:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


@router.post("/planos/{plano_id}/cobranca/simular-pagamento", dependencies=[Depends(_simulacao_habilitada)])
def simular_pagamento(
    request: Request, plano_id: int, usuario: Usuario = Depends(somente_cliente), db: Session = Depends(get_db)
):
    agora = agora_local()
    try:
        pagamento_service.simular_pagamento_do_plano(db, usuario.id, plano_id, agora)
    except contratacao_service.PlanoNaoEncontrado:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plano não encontrado.") from None
    except pagamento_service.SimulacaoRecusada as exc:
        return _plano_nao_pagavel(request, usuario, db, plano_id, agora, str(exc))
    except pagamento_service.SimulacaoIndisponivel as exc:
        detalhe = _detalhe_plano_ou_404(db, usuario, plano_id, agora)
        return _tela_plano(request, usuario, detalhe, str(exc), status.HTTP_503_SERVICE_UNAVAILABLE, db)
    return _redirecionar(f"/planos/{plano_id}/cobranca")

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache

import holidays
from dateutil.relativedelta import relativedelta
from sqlalchemy import delete, exists, select
from sqlalchemy.orm import Session

from app.core.config import (
    ANTECEDENCIA_PRIMEIRA_SESSAO_HORAS,
    CARENCIA_REMOCAO_BOLETO_DIAS_UTEIS,
    CARENCIA_REMOCAO_MINUTOS,
    DESCONTO_POR_DURACAO,
    DIAS_UTEIS,
    DIAS_UTEIS_VENCIMENTO_BOLETO,
    DURACAO_SESSAO_MINUTOS,
    FOLGA_BOLETO_DIAS_UTEIS,
    HORARIOS_ATENDIMENTO,
    PRAZO_PAGAMENTO_HORAS,
)
from app.core.fuso import utc_para_local
from app.models.especialidade import Especialidade
from app.models.funcionario import Funcionario
from app.models.pagamento import FormaPagamento, Pagamento, StatusPagamento
from app.models.plano import Plano
from app.models.sessao import Sessao, StatusSessao
from app.services.funcionario_service import STATUS_QUE_PRENDEM

DURACAO_SESSAO = timedelta(minutes=DURACAO_SESSAO_MINUTOS)
PRAZO_PAGAMENTO = timedelta(hours=PRAZO_PAGAMENTO_HORAS)
ANTECEDENCIA_PRIMEIRA_SESSAO = timedelta(hours=ANTECEDENCIA_PRIMEIRA_SESSAO_HORAS)
CARENCIA_REMOCAO = timedelta(minutes=CARENCIA_REMOCAO_MINUTOS)
FIM_DO_DIA = time(23, 59, 59)
FREQUENCIAS = (1, 2, 3)

JANELA_POR_DURACAO = {
    "quinzenal": relativedelta(days=14),
    "mensal": relativedelta(months=1),
    "bimestral": relativedelta(months=2),
    "anual": relativedelta(months=12),
}


class PlanoInvalido(ValueError):
    pass


class DiasSemanaInvalidos(PlanoInvalido):
    pass


class HorarioInvalido(PlanoInvalido):
    pass


class FrequenciaInvalida(PlanoInvalido):
    pass


class DuracaoInvalida(PlanoInvalido):
    pass


class ProfissionalIndisponivel(PlanoInvalido):
    pass


@dataclass(frozen=True)
class SimulacaoSessoes:
    sessoes: list[datetime]
    quantidade: int
    data_inicio: date
    data_fim: date
    feriados_pulados: list[date]


@dataclass(frozen=True)
class SimulacaoPlano:
    funcionario_id: int
    especialidade_id: int
    sessoes: list[datetime]
    quantidade: int
    valor_sessao: Decimal
    valor_bruto: Decimal
    desconto_percentual: int
    valor_desconto: Decimal
    valor_total: Decimal
    data_inicio: date
    data_fim: date
    feriados_pulados: list[date]
    conflitos: list[datetime]


def _lista_horarios() -> str:
    rotulos = [f"{hora:02d}:00" for hora in HORARIOS_ATENDIMENTO]
    return ", ".join(rotulos[:-1]) + " ou " + rotulos[-1]


def validar_dias_semana(dias_semana: list[int], frequencia_semanal: int) -> list[int]:
    if not dias_semana:
        raise DiasSemanaInvalidos("Escolha pelo menos um dia da semana.")
    if any(type(dia) is not int or not 0 <= dia <= 6 for dia in dias_semana):
        raise DiasSemanaInvalidos("Dia da semana inválido.")
    if len(set(dias_semana)) != len(dias_semana):
        raise DiasSemanaInvalidos("Escolha dias da semana diferentes.")
    if len(dias_semana) != frequencia_semanal:
        raise DiasSemanaInvalidos(f"Escolha exatamente {frequencia_semanal} dia(s) da semana.")
    return sorted(dias_semana)


def validar_horario(horario: time) -> time:
    if (horario.minute, horario.second, horario.microsecond) != (0, 0, 0) or horario.hour not in HORARIOS_ATENDIMENTO:
        raise HorarioInvalido(f"Escolha um horário em hora cheia: {_lista_horarios()}.")
    return horario


def validar_duracao(duracao: str) -> str:
    if duracao not in JANELA_POR_DURACAO:
        raise DuracaoInvalida("Escolha a duração do plano: quinzenal, mensal, bimestral ou anual.")
    return duracao


def _validar_agenda(dias_semana: list[int], frequencia_semanal: int, horario: time, duracao: str) -> list[int]:
    if type(frequencia_semanal) is not int or frequencia_semanal not in FREQUENCIAS:
        raise FrequenciaInvalida("A frequência deve ser de 1, 2 ou 3 vezes por semana.")
    validar_duracao(duracao)
    dias = validar_dias_semana(dias_semana, frequencia_semanal)
    if any(dia not in DIAS_UTEIS for dia in dias):
        raise DiasSemanaInvalidos("A clínica atende somente de segunda a sexta-feira.")
    validar_horario(horario)
    return dias


# Único ponto que instancia holidays.Brazil: sem language explícito, os nomes seguem o locale do sistema (sai inglês)
@lru_cache
def feriados_do_ano(ano: int) -> holidays.HolidayBase:
    return holidays.Brazil(years=ano, language="pt_BR", expand=False)


def eh_feriado(dia: date) -> bool:
    return dia in feriados_do_ano(dia.year)


def eh_dia_util(dia: date) -> bool:
    return dia.weekday() in DIAS_UTEIS and not eh_feriado(dia)


def somar_dias_uteis(dia: date, quantidade: int) -> date:
    while quantidade > 0:
        dia += timedelta(days=1)
        if eh_dia_util(dia):
            quantidade -= 1
    return dia


def subtrair_dias_uteis(dia: date, quantidade: int) -> date:
    while quantidade > 0:
        dia -= timedelta(days=1)
        if eh_dia_util(dia):
            quantidade -= 1
    return dia


def _datas_dos_dias(inicio: date, dias: list[int]):
    dia = inicio
    while True:
        if dia.weekday() in dias:
            yield dia
        dia += timedelta(days=1)


def _datas_ate(inicio: date, fim_exclusivo: date, dias: list[int]):
    for dia in _datas_dos_dias(inicio, dias):
        if dia >= fim_exclusivo:
            return
        yield dia


def simular_sessoes(
    dias_semana: list[int], horario: time, frequencia_semanal: int, duracao: str, agora: datetime
) -> SimulacaoSessoes:
    dias = _validar_agenda(dias_semana, frequencia_semanal, horario, duracao)

    limite = agora + ANTECEDENCIA_PRIMEIRA_SESSAO  # RN10 calcula a data e hora mínimas permitidas para a primeira sessão
    primeiro = next(d for d in _datas_dos_dias(limite.date(), dias) if datetime.combine(d, horario) >= limite) # encontre a primeira data selecionada cujo horário não seja anterior ao limite
    fim_janela = primeiro + JANELA_POR_DURACAO[duracao]  # exclusivo
    quantidade = sum(1 for _ in _datas_ate(primeiro, fim_janela, dias)) # conta quantas ocorrências dos dias selecionados existem dentro da janela (exemplo, se forem selecionadas segundas e quartas durante uma janela mensal, o sistema conta quantas segundas e quartas existem nesse período)

    sessoes: list[datetime] = []
    pulados: list[date] = []
    for dia in _datas_dos_dias(primeiro, dias):
        if len(sessoes) == quantidade:
            break
        if eh_feriado(dia):
            pulados.append(dia)
        else:
            sessoes.append(datetime.combine(dia, horario))

    return SimulacaoSessoes(sessoes, quantidade, sessoes[0].date(), sessoes[-1].date(), pulados)


def nome_do_feriado(dia: date) -> str:
    return feriados_do_ano(dia.year).get(dia, "")


def calcular_valor_total(valor_sessao: Decimal, quantidade: int) -> Decimal:
    return (valor_sessao * quantidade).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def aplicar_desconto(valor_bruto: Decimal, duracao: str) -> tuple[int, Decimal, Decimal]:
    percentual = DESCONTO_POR_DURACAO[duracao]
    valor_desconto = (valor_bruto * percentual / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return percentual, valor_desconto, valor_bruto - valor_desconto


def ocupa_horario(
    status: StatusSessao,
    plano_criado_em_utc: datetime,
    agora: datetime,
    data_primeira_sessao: date | None = None,
    forma: FormaPagamento | None = None,
) -> bool:
    if status != StatusSessao.PENDENTE_PAGAMENTO:
        return True
    return prazo_pagamento(plano_criado_em_utc, data_primeira_sessao, forma) >= agora  # RN09


def buscar_horarios_ocupados(
    db: Session, funcionario_id: int, inicio: datetime, fim: datetime, agora: datetime,
    ignorar_sessao_id: int | None = None,
) -> list[datetime]:
    consulta = (
        select(Sessao.data_hora, Sessao.status, Plano.criado_em, Plano.data_inicio, Pagamento.forma_pagamento)
        .join(Plano, Plano.id == Sessao.plano_id)
        .outerjoin(Pagamento, Pagamento.plano_id == Plano.id)
        .where(Plano.funcionario_id == funcionario_id)
        .where(Sessao.status.in_(STATUS_QUE_PRENDEM))
        .where(Sessao.data_hora > inicio - DURACAO_SESSAO)
        .where(Sessao.data_hora < fim + DURACAO_SESSAO)
    )
    if ignorar_sessao_id is not None:
        consulta = consulta.where(Sessao.id != ignorar_sessao_id)
    linhas = db.execute(consulta)
    return sorted(
        data_hora for data_hora, status, criado_em, data_inicio, forma in linhas
        if ocupa_horario(status, criado_em, agora, data_inicio, forma)
    )


def comparar_conflitos(propostas: list[datetime], ocupados_ordenados: list[datetime]) -> list[datetime]:
    conflitos = []
    for proposta in propostas:
        # Primeiro ocupado que termina depois do início da proposta; conflita se começar antes do fim dela
        indice = bisect_right(ocupados_ordenados, proposta - DURACAO_SESSAO)
        if indice < len(ocupados_ordenados) and ocupados_ordenados[indice] < proposta + DURACAO_SESSAO:
            conflitos.append(proposta)
    return sorted(conflitos)


def verificar_conflitos(
    db: Session, funcionario_id: int, datas_hora: list[datetime], agora: datetime, ignorar_sessao_id: int | None = None,
) -> list[datetime]:
    if not datas_hora:
        return []
    ocupados = buscar_horarios_ocupados(
        db, funcionario_id, min(datas_hora), max(datas_hora), agora, ignorar_sessao_id
    )
    return comparar_conflitos(datas_hora, ocupados)


def travar_agenda(db: Session, funcionario_id: int) -> None:
    # FOR UPDATE serializa confirmações simultâneas do mesmo profissional no PostgreSQL (o SQLite ignora)
    db.execute(select(Funcionario.usuario_id).where(Funcionario.usuario_id == funcionario_id).with_for_update())


def disponibilidade_semanal(db: Session, funcionario_id: int, duracao: str, agora: datetime) -> dict[int, list[int]]:
    validar_duracao(duracao)
    simulacoes = {
        (dia, hora): simular_sessoes([dia], time(hora), 1, duracao, agora).sessoes
        for dia in DIAS_UTEIS
        for hora in HORARIOS_ATENDIMENTO
    }
    todas = [sessao for sessoes in simulacoes.values() for sessao in sessoes]
    ocupados = buscar_horarios_ocupados(db, funcionario_id, min(todas), max(todas), agora)

    livres: dict[int, list[int]] = {dia: [] for dia in DIAS_UTEIS} # cria um dicionário com todos os dias utéis, inicialmente com as listas vazias
    for (dia, hora), sessoes in simulacoes.items(): # percorre cada combinação de dia e horário e para cada um verifica se as sessões simuladas entram em conflito com alguma sessão já existente
        if not comparar_conflitos(sessoes, ocupados):
            livres[dia].append(hora)
    return livres # devolve a lista com os horários disponíveis


def buscar_funcionario_ativo(db: Session, funcionario_id: int) -> Funcionario:
    funcionario = db.get(Funcionario, funcionario_id)
    if funcionario is None or not funcionario.ativo:
        raise ProfissionalIndisponivel("Este profissional não está disponível para novos planos.")
    return funcionario


def simular_plano(
    db: Session,
    funcionario_id: int,
    dias_semana: list[int],
    horario: time,
    frequencia_semanal: int,
    duracao: str,
    agora: datetime,
) -> SimulacaoPlano:
    funcionario = buscar_funcionario_ativo(db, funcionario_id)
    especialidade = db.get(Especialidade, funcionario.especialidade_id)

    simulacao = simular_sessoes(dias_semana, horario, frequencia_semanal, duracao, agora)
    valor_bruto = calcular_valor_total(especialidade.valor_sessao, simulacao.quantidade)
    percentual, valor_desconto, valor_total = aplicar_desconto(valor_bruto, duracao)
    return SimulacaoPlano(
        funcionario_id=funcionario_id,
        especialidade_id=especialidade.id,
        sessoes=simulacao.sessoes,
        quantidade=simulacao.quantidade,
        valor_sessao=especialidade.valor_sessao,
        valor_bruto=valor_bruto,
        desconto_percentual=percentual,
        valor_desconto=valor_desconto,
        valor_total=valor_total,
        data_inicio=simulacao.data_inicio,
        data_fim=simulacao.data_fim,
        feriados_pulados=simulacao.feriados_pulados,
        conflitos=verificar_conflitos(db, funcionario_id, simulacao.sessoes, agora),
    )


def vencimento_boleto(data_criacao: date, data_primeira_sessao: date) -> date:
    return min(
        somar_dias_uteis(data_criacao, DIAS_UTEIS_VENCIMENTO_BOLETO),
        subtrair_dias_uteis(data_primeira_sessao, FOLGA_BOLETO_DIAS_UTEIS),
    )


def boleto_disponivel(vencimento: date, agora: datetime) -> bool:
    return vencimento > agora.date()


def prazo_pagamento(
    plano_criado_em_utc: datetime, data_primeira_sessao: date | None = None, forma: FormaPagamento | None = None
) -> datetime:
    criado_local = utc_para_local(plano_criado_em_utc)
    if forma == FormaPagamento.BOLETO:
        return datetime.combine(vencimento_boleto(criado_local.date(), data_primeira_sessao), FIM_DO_DIA)
    return criado_local + PRAZO_PAGAMENTO


def limite_remocao(
    plano_criado_em_utc: datetime, data_primeira_sessao: date | None = None, forma: FormaPagamento | None = None
) -> datetime:
    prazo = prazo_pagamento(plano_criado_em_utc, data_primeira_sessao, forma)
    if forma == FormaPagamento.BOLETO:
        return datetime.combine(somar_dias_uteis(prazo.date(), CARENCIA_REMOCAO_BOLETO_DIAS_UTEIS), FIM_DO_DIA)
    return prazo + CARENCIA_REMOCAO


def forma_pagamento_do_plano(db: Session, plano_id: int) -> FormaPagamento | None:
    return db.scalar(select(Pagamento.forma_pagamento).where(Pagamento.plano_id == plano_id))


def prazo_do_plano(db: Session, plano: Plano) -> datetime:
    return prazo_pagamento(plano.criado_em, plano.data_inicio, forma_pagamento_do_plano(db, plano.id))


def plano_encerrado(data_fim: date, tem_sessao_pendente: bool, agora: datetime) -> bool:
    return data_fim < agora.date() and not tem_sessao_pendente


def tem_sessao_pendente():
    return exists().where(Sessao.plano_id == Plano.id, Sessao.status == StatusSessao.PENDENTE_PAGAMENTO)


def condicao_plano_ativo(agora: datetime):
    return (Plano.data_fim >= agora.date()) & ~tem_sessao_pendente()


def plano_esta_encerrado(db: Session, plano: Plano, agora: datetime) -> bool:
    pendente = db.scalar(select(tem_sessao_pendente().where(Plano.id == plano.id)))
    return plano_encerrado(plano.data_fim, bool(pendente), agora)


def remover_planos_vencidos(db: Session, agora: datetime) -> int:
    sessao_nao_pendente = exists().where(Sessao.plano_id == Plano.id, Sessao.status != StatusSessao.PENDENTE_PAGAMENTO)
    nao_pago = Pagamento.status.is_(None) | (Pagamento.status != StatusPagamento.CONFIRMADO)
    candidatos = db.execute(
        select(Plano.id, Plano.criado_em, Plano.data_inicio, Pagamento.forma_pagamento)
        .outerjoin(Pagamento, Pagamento.plano_id == Plano.id)
        .where(tem_sessao_pendente(), ~sessao_nao_pendente, nao_pago)
    ).all()
    ids = [
        id_ for id_, criado_em, data_inicio, forma in candidatos
        if limite_remocao(criado_em, data_inicio, forma) < agora
    ]
    if not ids:
        return 0
    try:
        db.execute(delete(Pagamento).where(Pagamento.plano_id.in_(ids)))
        db.execute(delete(Sessao).where(Sessao.plano_id.in_(ids)))
        db.execute(delete(Plano).where(Plano.id.in_(ids)))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(ids)

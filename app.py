from __future__ import annotations

import base64
import html
import json
import math
import os
import urllib.parse
import zipfile
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv

from src.auth_ui import access_gate, admin_accounts
from src.user_store import StoreError
from src.contact_table import render_contact_table
from src.data_updates import DataUpdateError, active_data_paths
from src.data_management_ui import render_data_management, remote_reviews
from src.demo import demo_data
from src.prospecting import (DEFAULT_TEMPLATE, EXCLUSIONS, PORTE_LABELS, cnpj_query,
                             filter_data, greeting, now_local, preferred_phone,
                             prepare_data, render_message, whatsapp_link)
from src.reviews import (REVIEW_LABELS, apply_reviews, combine_reviews, export_reviews,
                         load_review_registry, parse_review_files)
from src.state import get_reviews, get_states, import_reviews, init_db, record_attempt, confirm_contacts
from src.theme import theme_css
from src.utils import age_years, digits, normalize_text
from src.workflow import reconcile_queue, resolve_page

ROOT = Path(__file__).resolve().parent
st.set_page_config(page_title="AlphaLab | Prospecção", page_icon=str(ROOT / "assets/alphalab-symbol.svg"), layout="wide")
load_dotenv()
DATA_PATH = Path("data/companies.parquet")
META_PATH = Path("data/release.json")
REVIEW_PATH = ROOT / "config/reviewed_cnpjs.csv"


def _secret_or_env(name: str, default: str = "") -> str:
    try:
        if name in st.secrets:
            return str(st.secrets[name])
    except Exception:
        pass
    return os.getenv(name, default)


# Sem login, o banco local fica no volume de dados (quando configurado).
DATA_ROOT = Path(_secret_or_env("DATA_ROOT", str(Path.cwd())))
DATABASE_URL = _secret_or_env("DATABASE_URL") or f"sqlite:///{DATA_ROOT / 'data/contact_state.db'}"
os.environ["DATABASE_URL"] = DATABASE_URL


@st.cache_resource
def contact_engine(database_url: str):
    return init_db()


@st.cache_data(show_spinner=False)
def load_data(path: str, file_version: tuple[int, int]) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df["data_abertura"] = pd.to_datetime(df["data_abertura"], errors="coerce")
    return df


def handle_contact_redirect(df: pd.DataFrame, engine):
    qp = st.query_params
    cnpj, attempt_id, phone = qp.get("contact"), qp.get("attempt"), qp.get("phone")
    if not all([cnpj, attempt_id, phone]) or not (qp.get("msg") or qp.get("template")):
        return False
    valid = df[df["cnpj"].astype(str) == str(cnpj)]
    if valid.empty:
        st.error("CNPJ não encontrado na base local. O contato não foi registrado.")
        return True
    if bool(valid.iloc[0].get("reviewed", False)):
        st.warning("Esta empresa está na lista de revisão e não deve receber nova abordagem. Nenhuma tentativa foi registrada.")
        return True
    allowed = {normalize_text(valid.iloc[0].get(f"whatsapp_{i}")) for i in (1, 2)} - {""}
    if str(phone) not in allowed:
        st.error("Telefone não corresponde ao CNPJ na base local. O contato não foi registrado.")
        return True
    name = str(qp.get("name", ""))
    try:
        # Links novos recalculam a saudação no clique; links antigos com msg
        # continuam compatíveis, preservando %, +, acentos e tentativas idempotentes.
        message = (render_message(str(qp["template"]), name, str(qp.get("sender", "")),
                                  qp.get("salutation")) if qp.get("template") else str(qp["msg"]))
    except (ValueError, KeyError) as exc:
        st.error(f"Mensagem inválida: {exc}")
        return True
    if store is not None:
        store.record_attempt(str(attempt_id), str(cnpj), str(phone), name, message)
    else:
        record_attempt(attempt_id=str(attempt_id), cnpj=str(cnpj), phone=str(phone),
                       contact_name=name, message=message, engine=engine)
    wa_url = f"https://wa.me/{urllib.parse.quote(str(phone))}?text={urllib.parse.quote(message)}"
    st.caption("Abertura registrada. Abrindo WhatsApp…")
    components.html(f"<script>window.parent.location.replace({json.dumps(wa_url)});</script>", height=0)
    st.link_button("Abrir WhatsApp manualmente", wa_url)
    st.caption("O histórico registra a abertura do contato; o envio é confirmado no WhatsApp.")
    return True


def action_link(url: str, label: str) -> str:
    return (f'<a class="contact-action" href="{html.escape(url, quote=True)}" '
            f'target="cnpj-whatsapp">{html.escape(label)}</a>')


def save_contacted(numbers, visible, engine):
    try:
        if store is not None:
            added, existing = store.confirm_contacts(numbers, visible)
        else:
            # Não publique novos históricos de prospecção no repositório público.
            added, existing = confirm_contacts(numbers, visible, engine)
        remote_reviews.clear()
        st.session_state["contact_result"] = f"{added} empresa(s) marcada(s) como contatada(s); {existing} já registrada(s). A lista foi atualizada."
        st.rerun()
    except (ValueError, DataUpdateError, StoreError) as exc:
        st.session_state["contact_error"] = str(exc)
        st.rerun()


def save_out_of_profile(cnpj, visible, engine):
    """Registra descarte explícito, sem registrar tentativa ou contato."""
    try:
        allowed = set(visible.loc[~visible["reviewed"], "cnpj"].astype(str))
        if cnpj not in allowed:
            raise ValueError("A empresa não está disponível para revisão.")
        record = {"cnpj": cnpj, "status": "fora_perfil",
                  "source": "Descarte manual no aplicativo"}
        added, existing = (store.import_reviews([record]) if store is not None
                           else import_reviews([record], engine))
        remote_reviews.clear()
        st.session_state["contact_result"] = (
            f"{added} empresa(s) marcada(s) fora do perfil; {existing} já revisada(s)."
        )
        st.rerun()
    except (ValueError, DataUpdateError, StoreError) as exc:
        st.session_state["contact_error"] = str(exc)
        st.rerun()


# Acesso direto por padrão, inclusive com Secrets antigos de Supabase.
# Reativar autenticação exige uma escolha explícita do operador.
store = access_gate(_secret_or_env) if _secret_or_env("REQUIRE_APP_LOGIN", "false").strip().lower() == "true" else None
preferences = {}
if store is not None:
    try:
        preferences = store.preferences()
        if st.session_state.get("preferences_for") != store.user_id:
            st.session_state["appearance"] = preferences.get("appearance", "Claro") if preferences.get("appearance") in {"Claro", "Escuro"} else "Claro"
            st.session_state["preferences_for"] = store.user_id
    except StoreError as exc:
        st.error(str(exc))
        st.stop()

with st.sidebar:
    appearance = st.radio("Aparência", ["Claro", "Escuro"], horizontal=True, key="appearance")
logo_path = ROOT / "assets" / ("alphalab-logo-reverse.svg" if appearance == "Escuro" else "alphalab-logo.svg")
logo = base64.b64encode(logo_path.read_bytes()).decode()
st.markdown("<style>" + theme_css(appearance) + "</style>", unsafe_allow_html=True)
st.markdown(f'<div class="brand-header"><img src="data:image/svg+xml;base64,{logo}" alt="AlphaLab">'
            '<span>Dados · Prospecção · Relacionamento</span></div>', unsafe_allow_html=True)
st.markdown('<div class="eyebrow">INTELIGÊNCIA PARA SEU PRÓXIMO CONTATO</div>', unsafe_allow_html=True)
st.title("Encontre empresas. Inicie conversas.")
st.caption("Escolha seu território, refine o público e organize seus contatos em um só lugar.")

data_root = DATA_ROOT
try:
    admin_accounts(store)
    data_client = render_data_management(data_root, _secret_or_env, store=store)
except StoreError as exc:
    st.error(str(exc))
    st.stop()
DATA_PATH, META_PATH = active_data_paths(data_root, Path.cwd())
if message := st.session_state.pop("base_loaded_message", None):
    st.success(message)
if message := st.session_state.pop("contact_result", None):
    st.success(message)
if message := st.session_state.pop("contact_error", None):
    st.error(message)

meta = {}
if META_PATH.exists():
    try:
        meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        pass
now = now_local()
today = now.date()
demo_mode = not DATA_PATH.exists()
if demo_mode:
    st.info("Demonstração com empresas fictícias. A base real ainda está sendo preparada; os contatos estão desativados.")
    df = demo_data(today)
    engine = None
else:
    version = DATA_PATH.stat()
    df = load_data(str(DATA_PATH), (version.st_mtime_ns, version.st_size))
    engine = contact_engine(DATABASE_URL) if store is None else None
df = prepare_data(df, meta)
if store is not None:
    try:
        reviews = store.get_reviews()
    except StoreError as exc:
        st.error(str(exc))
        st.stop()
else:
    registry = combine_reviews(load_review_registry(REVIEW_PATH), load_review_registry(ROOT / "state/contacted_cnpjs.csv"))
    if data_client:
        try:
            registry = combine_reviews(registry, remote_reviews(_secret_or_env("GITHUB_DATA_TOKEN"), data_client.repository, data_client.branch))
        except DataUpdateError as exc:
            st.warning(f"Não foi possível sincronizar o histórico remoto: {exc}")
    reviews = combine_reviews(registry, [] if demo_mode else get_reviews(engine))
df = apply_reviews(df, reviews)
if not demo_mode and handle_contact_redirect(df, engine):
    st.stop()
df["idade_anos"] = df["data_abertura"].map(lambda opening: age_years(opening, today))
if meta and not demo_mode:
    st.caption(f"Receita Federal · {meta.get('receita_release', '—')} · {len(df):,} estabelecimentos ativos não-MEI na base")

if not demo_mode:
    if st.button("Atualizar histórico", help="Recarrega as confirmações de contato e as revisões."):
        remote_reviews.clear()
        st.rerun()
try:
    states = pd.DataFrame() if demo_mode else pd.DataFrame(store.get_states(df["cnpj"].astype(str).tolist()) if store else get_states(df["cnpj"].astype(str).tolist(), engine=engine))
except StoreError as exc:
    st.error(str(exc))
    st.stop()
if not states.empty:
    df = df.merge(states, on="cnpj", how="left")
else:
    df["attempt_count"], df["last_attempt_at"] = 0, ""
df["attempt_count"] = pd.to_numeric(df["attempt_count"], errors="coerce").fillna(0).astype(int)

with st.sidebar:
    st.image(str(logo_path), width=155)
    with st.expander("Importar empresas já revisadas"):
        st.caption("Oculta empresas já contatadas ou descartadas, sem registrar mensagens enviadas. Aceita ZIP, Excel (.xlsx), CSV e TXT com CNPJ.")
        files = st.file_uploader("Listas de empresas", type=["zip", "xlsx", "csv", "txt"],
                                 accept_multiple_files=True, disabled=demo_mode)
        review_status = st.selectbox("Motivo da revisão", list(REVIEW_LABELS), format_func=REVIEW_LABELS.get,
                                     disabled=demo_mode)
        if result := st.session_state.pop("review_import_result", None):
            st.success(result)
        if files and not demo_mode:
            try:
                report = parse_review_files([(f.name, f.getvalue()) for f in files], review_status)
                st.write(f"{len(report.records):,} CNPJs únicos · {report.duplicates:,} repetições · {report.invalid_rows:,} inválidos.")
                if report.invalid_rows or report.blank_rows:
                    st.warning(f"Ignorados: {report.invalid_rows} CNPJs inválidos e {report.blank_rows} células vazias.")
                for ignored in report.ignored:
                    st.caption(f"Ignorado: {ignored}")
                if report.records:
                    preview = pd.DataFrame(list(report.records.values())[:10])[["cnpj", "status"]]
                    preview["status"] = preview["status"].map(REVIEW_LABELS)
                    st.dataframe(preview, hide_index=True)
                    if st.button("Importar CNPJs revisados"):
                        added, existing = store.import_reviews(report.records.values()) if store else import_reviews(report.records.values(), engine)
                        st.session_state["review_import_result"] = f"{added} novos registros salvos; {existing} já estavam importados. A lista acompanha as próximas cargas da Receita."
                        st.rerun()
                else:
                    st.warning("Nenhum CNPJ válido encontrado. Use a coluna CNPJ ou uma lista de 14 dígitos.")
            except (ValueError, StoreError, zipfile.BadZipFile, OSError) as exc:
                st.error(f"Não foi possível importar: {exc}")
        st.download_button("Baixar lista de revisão", export_reviews(reviews), "cnpjs_revisados.csv",
                           "text/csv", disabled=demo_mode or not reviews)
        st.caption("Use ‘Baixar lista de revisão’ como backup das importações e dos contatos confirmados.")
        if store is None and DATABASE_URL.startswith("sqlite:"):
            st.caption("Histórico em SQLite. Em hospedagens com disco temporário, guarde o CSV de backup ou configure um banco persistente.")
    st.caption("Contatos, revisões e preferências pertencem à sua conta." if store else "Acesso direto: histórico compartilhado entre visitantes. Use uma hospedagem de acesso restrito para trabalho privado.")
    st.subheader("Seu público")
    cities = sorted(df["cidade_label"].unique())
    city_sel = st.multiselect("Cidade / UF", cities, help="Sem seleção: todas as cidades já carregadas.")
    geographic = df[df["cidade_label"].isin(city_sel)] if city_sel else df
    bairros = sorted(geographic["bairro_key"].unique())
    # Retira seleções que deixaram de existir ao trocar a cidade.
    st.session_state["bairros"] = [x for x in st.session_state.get("bairros", []) if x in bairros]
    bairro_sel = st.multiselect("Bairro", bairros, key="bairros", help="Selecione um ou vários bairros. Variações de acento e espaços são agrupadas.")
    portes = st.multiselect("Porte da empresa", list(PORTE_LABELS), default=["01", "03"], format_func=PORTE_LABELS.get)
    st.caption("ME e EPP selecionados por padrão. O enquadramento vem do cadastro CNPJ.")
    min_age = st.number_input("Idade mínima da empresa (anos)", min_value=0.0, max_value=100.0, value=1.0, step=0.5)
    max_age_enabled = st.checkbox("Limitar idade máxima")
    max_age = st.number_input("Idade máxima (anos)", min_value=0.0, max_value=200.0, value=2.0, step=0.5, disabled=not max_age_enabled)
    st.divider()
    st.markdown("**Atividades fora do foco**")
    exclude_accounting = st.checkbox("Remover escritórios/serviços contábeis", value=True)
    exclusions = st.multiselect("Remover também", list(EXCLUSIONS), default=list(EXCLUSIONS), format_func=lambda k: EXCLUSIONS[k]["label"])
    only_phone = st.checkbox("Somente com telefone", value=True)
    only_mobile = st.checkbox("Somente celular provável", value=False)
    contact_status = st.selectbox("Histórico de contato", ["Não contatadas", "Todos", "Contatadas"])
    hide_reviewed = st.checkbox("Ocultar empresas já revisadas", value=True)
    st.caption(f"Lista de revisão: {len(reviews):,} CNPJs; {int(df['reviewed'].sum()):,} presentes nesta base. Ao exibir, os links de contato continuam desativados.")
    search = st.text_input("Buscar empresa/CNPJ/CNAE", placeholder="Nome, CNPJ ou atividade")
    st.caption("CNPJ aceito: 12.345.678/0001-90 ou 12345678000190 (14 dígitos). A busca respeita os filtros selecionados.")


filtered = filter_data(df, cities=city_sel, neighborhoods=bairro_sel, portes=portes, exclusions=exclusions,
                       exclude_accounting=exclude_accounting, min_age=min_age,
                       max_age=max_age if max_age_enabled else None, only_phone=only_phone,
                       only_mobile=only_mobile, contact_status=contact_status, search=search,
                       hide_reviewed=hide_reviewed)
# A fila é independente dos filtros; uma revisão ou ausência na base a invalida.
# Não elimine a fila caso a base real esteja temporariamente indisponível.
if not demo_mode:
    eligible_contacts = set(df.loc[~df["reviewed"], "cnpj"].astype(str))
    st.session_state["contact_queue"] = reconcile_queue(
        st.session_state.get("contact_queue", []), eligible_contacts
    )
c1, c2, c3 = st.columns(3)
c1.metric("Empresas no filtro", f"{len(filtered):,}")
c2.metric("Bairros no filtro", str(filtered["bairro_key"].nunique()))
c3.metric("Cidades carregadas", str(df["cidade_label"].nunique()))

with st.expander("Mensagem e saudação", expanded=True):
    left, right = st.columns(2)
    with left:
        mode = st.selectbox("Saudação", ["Automática pelo horário", "Personalizada"])
        manual = st.text_input("Saudação personalizada", value="Olá", disabled=mode != "Personalizada")
        salutation = manual.strip() if mode == "Personalizada" else None
        sender = st.text_input("Sua apresentação", value=preferences.get("sender", _secret_or_env("CONTACT_SENDER", "Daniel do Sebrae")))
    with right:
        template = st.text_area("Mensagem", value=preferences.get("template", _secret_or_env("CONTACT_TEMPLATE", DEFAULT_TEMPLATE)), height=110,
                                help="Campos disponíveis: {saudacao}, {nome} e {remetente}.")
        st.caption(f"Agora: {greeting(now)} · {now:%H:%M} em Brasília. Bom dia das 6h às 11h59; boa tarde até 17h59; boa noite das 18h às 5h59.")
    try:
        st.code(render_message(template, "Maria", sender, salutation), language=None)
    except (ValueError, KeyError) as exc:
        st.error(str(exc))
        st.stop()
    if store is not None and st.button("Salvar minhas preferências", key="save_preferences"):
        try:
            store.save_preferences({"sender": sender, "template": template, "appearance": appearance})
            st.success("Suas preferências foram salvas.")
        except (StoreError, ValueError) as exc:
            st.error(str(exc))
    st.caption("Na tabela, a saudação automática é atualizada no clique, inclusive quando a página ficou aberta por horas. A fila e a revisão individual usam a prévia atual.")

queue = st.session_state.get("contact_queue", [])
with st.expander(f"Fila de contatos · {len(queue)} pendentes", expanded=bool(queue)):
    if demo_mode:
        st.caption("A fila real ficará disponível quando a base for carregada.")
    elif queue:
        current = df[df["cnpj"].astype(str).eq(queue[0])].iloc[0]
        visible_ids = set(filtered["cnpj"].astype(str))
        outside = sum(n not in visible_ids for n in queue)
        st.write(f"**Próximo:** {current['razao_social']} — {current['bairro']} · {current['cidade_label']}")
        st.caption(f"CNPJ: {current['cnpj']} · {outside} contato(s) fora dos filtros atuais.")
        if queue[0] not in visible_ids:
            st.info("Este contato foi incluído anteriormente e está fora do recorte atual.")
        phone = preferred_phone(current)
        if phone:
            st.code(render_message(template, current["primeiro_nome"], sender, salutation), language=None)
            st.markdown(action_link(whatsapp_link(current, phone, template, sender,
                                                  salutation=salutation),
                                    "Abrir contato da fila"), unsafe_allow_html=True)
        else:
            st.warning("Este registro não tem mais telefone disponível na base.")
        a, b, d = st.columns(3)
        if a.button("Confirmar contato", disabled=not phone, key="confirm_queue"):
            save_contacted([str(current["cnpj"])], df, engine)
        if b.button("Adiar para o fim da fila", disabled=len(queue) < 2):
            st.session_state["contact_queue"] = queue[1:] + queue[:1]
            st.rerun()
        if d.button("Retirar da fila"):
            st.session_state["contact_queue"] = queue[1:]
            st.rerun()
        if st.checkbox("Esta empresa está fora do perfil", key=f"discard_queue_{queue[0]}"):
            if st.button("Confirmar descarte", key=f"discard_queue_button_{queue[0]}"):
                save_out_of_profile(str(current["cnpj"]), df, engine)
        if st.checkbox("Quero limpar toda a fila", key="confirm_clear_queue"):
            if st.button("Limpar fila", key="clear_queue"):
                st.session_state["contact_queue"] = []
                st.rerun()
    else:
        st.caption("Adicione empresas na seção abaixo da tabela. A fila mantém os contatos ao trocar filtros ou páginas durante esta sessão.")
    st.caption("Abrir, adiar ou retirar da fila não confirma abordagem. Somente a confirmação registra o contato.")

st.subheader("Empresas para contato")
st.caption("Selecione empresas na lista para abrir vários WhatsApps de uma vez, ou use o link individual. O envio é confirmado por você em cada conversa.")
if filtered.empty:
    searched_cnpj = cnpj_query(search)
    reviewed_match = df[df["cnpj"].map(digits).eq(searched_cnpj)] if searched_cnpj else pd.DataFrame()
    if not reviewed_match.empty and reviewed_match["reviewed"].any():
        st.info("Este CNPJ está marcado como revisado anteriormente e foi retirado da prospecção. Para consultar, desmarque ‘Ocultar empresas já revisadas’ e confira os demais filtros.")
    elif searched_cnpj and df["cnpj"].map(digits).eq(searched_cnpj).any():
        st.info("CNPJ encontrado na base, mas oculto pelos filtros atuais. Confira cidade, bairro, porte, idade, atividades, telefone e histórico de contato.")
    elif searched_cnpj:
        st.info("Este CNPJ não consta na base carregada. A base contém estabelecimentos ativos não-MEI das cidades já carregadas.")
    else:
        st.info("Nenhuma empresa atende aos filtros atuais. Amplie os bairros, portes ou atividades selecionados.")
    # Quando a busca não tem resultados, a próxima consulta deve começar na primeira página.
    st.session_state.pop("filter_signature", None)
    st.session_state["page_number"] = 1
    st.stop()
page_size = st.selectbox("Empresas por página", [20, 50, 100], key="page_size")
pages = math.ceil(len(filtered) / page_size)
signature = (tuple(sorted(city_sel)), tuple(sorted(bairro_sel)), tuple(sorted(portes)),
             tuple(sorted(exclusions)), exclude_accounting, min_age,
             max_age if max_age_enabled else None, only_phone, only_mobile,
             contact_status, search.strip(), hide_reviewed, page_size)
previous_signature = st.session_state.get("filter_signature")
target_page = resolve_page(st.session_state.get("page_number"), previous_signature,
                           signature, pages)
selector_key = f"page_selector_{hash(signature)}_{pages}"
if previous_signature != signature:
    st.session_state.pop(selector_key, None)
st.session_state["filter_signature"] = signature
page_num = st.number_input("Página", min_value=1, max_value=pages, value=target_page,
                           step=1, key=selector_key)
st.session_state["page_number"] = page_num
page = filtered.iloc[(page_num - 1) * page_size:page_num * page_size]
st.caption(f"Página {page_num} de {pages} · até {page_size} empresas por página")
event = render_contact_table(page, template, sender, salutation, demo_mode, appearance)
if isinstance(event, dict) and event.get("id") and event.get("id") != st.session_state.get("last_contact_event"):
    st.session_state["last_contact_event"] = event["id"]
    if event.get("action") == "mark_contacted" and not demo_mode:
        save_contacted(event.get("cnpjs"), page, engine)

with st.expander("Adicionar empresas desta página à fila"):
    labels = {str(r.cnpj): f"{r.razao_social} · {r.bairro} · {r.cnpj}"
              for r in page.itertuples(index=False)
              if not r.reviewed and preferred_phone(r._asdict())}
    st.session_state["chosen_contacts"] = [
        n for n in st.session_state.get("chosen_contacts", []) if n in labels
    ]
    selected = st.multiselect("Contatos desta página", list(labels), format_func=labels.get,
                              key="chosen_contacts")
    a, b = st.columns(2)
    if a.button("Adicionar selecionados à fila", disabled=demo_mode or not selected):
        st.session_state["contact_queue"] = reconcile_queue(
            st.session_state.get("contact_queue", []) + selected, eligible_contacts
        )
        st.rerun()
    if b.button("Adicionar esta página à fila", disabled=demo_mode or not labels):
        st.session_state["contact_queue"] = reconcile_queue(
            st.session_state.get("contact_queue", []) + list(labels), eligible_contacts
        )
        st.rerun()
    st.caption("Somente empresas não revisadas com telefone disponível podem entrar na fila.")

with st.expander("Revisar nome e telefone de uma empresa"):
    options = filtered["cnpj"].astype(str).tolist()
    all_labels = {str(r.cnpj): f"{r.razao_social} — {r.bairro} — {r.cnpj}" for r in filtered.itertuples()}
    selected_cnpj = st.selectbox("Empresa", options, format_func=all_labels.get)
    row = filtered[filtered["cnpj"].astype(str).eq(selected_cnpj)].iloc[0]
    contact_name = st.text_input("Nome usado na saudação", value=normalize_text(row["primeiro_nome"]), key=f"contact_name_{selected_cnpj}")
    st.caption(f"Sócios PF: {normalize_text(row.get('nomes_socios')) or '—'} · Origem: {normalize_text(row.get('origem_nome_contato')) or '—'}")
    if not contact_name:
        st.warning("Nome não identificado. A mensagem usa ‘a pessoa responsável’; revise antes do contato.")
    st.code(render_message(template, contact_name, sender, salutation), language=None)
    phones = list(dict.fromkeys(normalize_text(row.get(f"whatsapp_{i}")) for i in (1, 2)))
    phones = [phone for phone in phones if phone]
    if row["reviewed"]:
        st.info(f"{row['review_label']}. Este contato foi retirado da prospecção.")
    elif demo_mode:
        st.button("Abrir WhatsApp", disabled=True)
    elif phones:
        phone = st.selectbox("Número", phones)
        st.markdown(action_link(whatsapp_link(row, phone, template, sender, name=contact_name, salutation=salutation), "Abrir WhatsApp"), unsafe_allow_html=True)
    else:
        st.warning("Não há telefone válido neste registro.")
    if st.button("Marcar esta empresa como contatada", disabled=demo_mode or bool(row["reviewed"]), key="mark_manual"):
        save_contacted([str(row["cnpj"])], filtered, engine)
    if not demo_mode and not bool(row["reviewed"]):
        if st.checkbox("Esta empresa está fora do perfil", key=f"discard_manual_{selected_cnpj}"):
            if st.button("Confirmar descarte", key=f"discard_manual_button_{selected_cnpj}"):
                save_out_of_profile(str(row["cnpj"]), filtered, engine)

with st.expander("Sobre a abertura em lote e o envio"):
    st.write("Os links abrem diretamente o WhatsApp Web, sem outra página deste aplicativo. Após as conversas, marque as empresas selecionadas como contatadas. A confirmação atualiza o histórico e retira essas empresas das próximas listas. Abrir uma aba não confirma o envio da mensagem.")
    st.write("Para enviar sem confirmar cada conversa, a integração adequada é a WhatsApp Business Platform (Cloud API), com contatos que autorizaram receber mensagens e modelos aprovados.")
    st.caption("A base pública do CNPJ não registra essa autorização. A integração de envio depende de configurar a conta/API e uma lista autorizada. Conta verificada também está sujeita às regras do WhatsApp.")

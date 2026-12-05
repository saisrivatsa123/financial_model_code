"""Floating, session-private Streamlit UI for the existing FinanceAgent."""
from pathlib import Path
import hashlib
import logging
import os
import tempfile
from threading import RLock
from uuid import uuid4

import pandas as pd
import streamlit as st

PREFIX = 'finance_bot_'
HISTORY_LIMIT = 20
LOG = logging.getLogger(__name__)


class SharedGGUF:
    """Use core's existing llama.cpp client and the email poller's generation lock."""
    def tokenize(self, *args, **kwargs):
        import core
        client = core.get_llm().client
        with core._GEN_LOCK:
            return client.tokenize(*args, **kwargs)

    def __call__(self, *args, **kwargs):
        import core
        client = core.get_llm().client
        with core._GEN_LOCK:
            return client(*args, **kwargs)


@st.cache_resource(show_spinner=False)
def _embedding_bundle():
    from finance_rag_agent import load_embeddings
    return load_embeddings(), RLock()


class LazyEmbeddings:
    def encode(self, *args, **kwargs):
        model, lock = _embedding_bundle()
        with lock:
            return model.encode(*args, **kwargs)


def _get_agent(state):
    """Read latest Neon rows on every question; rebuild only if contents changed."""
    from finance_rag_agent import FIELDS, FinanceAgent, Snapshot, load_neon
    dsn = os.getenv('NEON_DATABASE_URL') or os.getenv('DATABASE_URL')
    if not dsn:
        raise RuntimeError('Database connection is not configured')
    records = load_neon(dsn)  # read-only PostgreSQL transaction; no sample fallback
    # Hash only in session memory. Detect edits/deletions as well as new records.
    signature = hashlib.sha256()
    for row in sorted(records, key=lambda r: str(r.get('id'))):
        signature.update(repr(tuple(row.get(f) for f in FIELDS)).encode('utf-8'))
        signature.update(b'\0')
    fingerprint = signature.hexdigest()
    old = state.get(PREFIX+'agent')
    if old is not None and state.get(PREFIX+'fingerprint') == fingerprint:
        return old
    if PREFIX+'reports' not in state:
        state[PREFIX+'reports'] = tempfile.TemporaryDirectory(prefix='finance_chat_')
    store = Snapshot(records, 'NEON TRANSACTIONS (read-only snapshot)')
    try:
        model = None if os.getenv('FINANCE_CHAT_USE_GPT2', '1') == '0' else SharedGGUF()
        agent = FinanceAgent(store, model, LazyEmbeddings(), state[PREFIX+'reports'].name)
    except Exception:
        store.conn.close()
        raise
    if old is not None:
        # Preserve prior query context, not old database rows. New scope is evaluated
        # against the new snapshot; chart exports already in history remain unchanged.
        agent.previous = old.previous
        agent.previous_tasks = getattr(old, 'previous_tasks', None)
        old.store.conn.close()
    state[PREFIX+'agent'] = agent
    state[PREFIX+'fingerprint'] = fingerprint
    return agent


def _delete_exports(result):
    for value in result.get('files', {}).values():
        try:
            Path(value).unlink(missing_ok=True)
        except OSError:
            pass


def _clear():
    s = st.session_state
    for _, result, _ in s.get(PREFIX+'history', []):
        _delete_exports(result)
    s[PREFIX+'history'] = []
    agent = s.pop(PREFIX+'agent', None)
    if agent is not None:
        agent.store.conn.close()
    s.pop(PREFIX+'fingerprint', None)
    directory = s.pop(PREFIX+'reports', None)
    if directory is not None:
        directory.cleanup()


def _toggle(key):
    s = st.session_state
    s[key] = not s.get(key, False)


def _render_result(result, key):
    st.text(str(result.get('answer', 'No answer returned.')))
    if result.get('error'):
        return
    st.caption(str(result.get('scope', '')))
    if result.get('chart_warning'):
        st.warning(result['chart_warning'])
    if result.get('chart_note'):
        st.info(result['chart_note'])
    fig = result.get('figure')
    if fig is not None:
        st.plotly_chart(fig, width='stretch', key=key+'_figure',
                       config={'displaylogo': False, 'responsive': True,
                               'toImageButtonOptions': {'format': 'png', 'scale': 2}})
    with st.expander('Calculation details and transactions'):
        st.caption(f"{result.get('source', '')} | Snapshot: {result.get('loaded_at', '')}")
        if result.get('metrics'):
            st.dataframe(pd.DataFrame(list(result['metrics'].items()), columns=['Metric', 'Value']).astype(str), hide_index=True, width='stretch')
        if result.get('series'):
            st.dataframe(pd.DataFrame(result['series']), hide_index=True, width='stretch')
        if result.get('records'):
            st.dataframe(pd.DataFrame(result['records']), hide_index=True, width='stretch')
        st.caption(str(result.get('model_status', '')))
        st.caption(str(result.get('note', '')))
    for name, value in result.get('files', {}).items():
        path = Path(value)
        if path.is_file():
            st.download_button(f'Download {name.upper()}', path.read_bytes(), file_name=path.name,
                               mime='application/pdf' if name == 'pdf' else 'image/png',
                               key=key+'_'+name, on_click='ignore')
    # PNG export failures should be visible even when the details expander is closed.
    note = str(result.get('note', ''))
    if 'PNG export unavailable' in note or 'Dashboard PNG unavailable' in note:
        st.caption('Server PNG export unavailable. Use the chart toolbar to save the chart, or install Kaleido and Chrome.')


def _render_turn(question, result, key):
    with st.chat_message('user'):
        st.text(question)
    with st.chat_message('assistant', avatar='🤖'):
        _render_result(result, key)


CSS = '''<style>
.st-key-finance_bot_launcher {
    position: fixed !important; bottom: max(18px, env(safe-area-inset-bottom)) !important;
    right: max(22px, env(safe-area-inset-right)) !important;
    width: 62px !important; z-index: 1001 !important;
}
.st-key-finance_bot_launcher button {
    width: 62px !important; height: 62px !important; min-height: 62px !important;
    border-radius: 50% !important; background: #2563eb !important;
    color: white !important; border: 2px solid rgba(255,255,255,.8) !important;
    box-shadow: 0 5px 24px rgba(15,23,42,.3) !important;
}
.st-key-finance_bot_launcher button p {font-size: 26px !important; line-height: 1 !important;}
.st-key-finance_bot_panel, .st-key-finance_bot_panel_wide {
    position: fixed !important; right: 22px !important; bottom: 92px !important;
    width: min(540px, calc(100vw - 44px)) !important;
    max-height: calc(100dvh - 110px) !important; overflow-y: auto !important;
    z-index: 1000 !important; padding: 16px !important; box-sizing: border-box !important;
    background: var(--st-background-color, light-dark(#fff, #151922)) !important;
    border: 1px solid rgba(128,128,128,.36) !important; border-radius: 18px !important;
    box-shadow: 0 12px 48px rgba(15,23,42,.28) !important;
}
.st-key-finance_bot_panel_wide {width: min(1120px, calc(100vw - 44px)) !important;}
.st-key-finance_bot_history {max-height: min(48dvh, 470px) !important;}
.st-key-finance_bot_panel [data-testid="stChatMessage"],
.st-key-finance_bot_panel_wide [data-testid="stChatMessage"] {min-width: 0;}
@media (max-width: 640px) {
    .st-key-finance_bot_launcher {right: 12px !important; bottom: 12px !important;}
    .st-key-finance_bot_panel, .st-key-finance_bot_panel_wide {
        right: 8px !important; bottom: 82px !important; width: calc(100vw - 16px) !important;
        padding: 10px !important; max-height: calc(100dvh - 92px) !important;
    }
}
</style>'''


@st.fragment
def render_finance_chat():
    """Call once at the bottom of app.py, after the app's existing password gate."""
    s = st.session_state
    s.setdefault(PREFIX+'history', [])
    s.setdefault(PREFIX+'open', False)
    s.setdefault(PREFIX+'wide', False)
    st.html(CSS)
    with st.container(key=PREFIX+'launcher'):
        st.button('✕' if s[PREFIX+'open'] else '🤖', key=PREFIX+'toggle',
                  help='Close finance chat' if s[PREFIX+'open'] else 'Open finance chat',
                  on_click=_toggle, args=(PREFIX+'open',), width='stretch')
    if not s[PREFIX+'open']:
        return
    with st.container(key=PREFIX+('panel_wide' if s[PREFIX+'wide'] else 'panel')):
        heading, expand = st.columns([3, 1])
        heading.markdown('**🤖 Private Finance AI**')
        expand.button('Shrink' if s[PREFIX+'wide'] else 'Expand', key=PREFIX+'expand',
                      on_click=_toggle, args=(PREFIX+'wide',), width='stretch')
        st.caption('Ask My Transactions · read-only Neon data')
        st.button('Clear chat', key=PREFIX+'clear', on_click=_clear)
        history = st.container(height=420, key=PREFIX+'history', border=False)
        with history:
            if not s[PREFIX+'history']:
                with st.chat_message('assistant', avatar='🤖'):
                    st.write('Ask me about your recorded transactions, spending, charts or reports.')
                    st.caption('Try: Generate a pie and bar chart side by side for my expenses this month.')
            for q, result, turn_id in s[PREFIX+'history']:
                _render_turn(q, result, turn_id)
        question = st.chat_input('Ask about your transactions…', key=PREFIX+'input', max_chars=1500)
        if question and question.strip():
            question = question.strip()
            turn_id = PREFIX+uuid4().hex
            with history:
                with st.chat_message('user'):
                    st.text(question)
                with st.chat_message('assistant', avatar='🤖'):
                    try:
                        with st.spinner('Reading transactions and preparing your answer…'):
                            agent = _get_agent(s)
                            result = agent.ask(question)
                    except Exception as exc:
                        # Avoid displaying exception strings that may contain financial data or credentials.
                        LOG.error('Finance chat failed (%s)', type(exc).__name__)
                        result = {'answer': f'Unable to complete the request ({type(exc).__name__}). Check the database, model and installed dependencies.', 'error': True, 'files': {}}
                    s[PREFIX+'history'].append((question, result, turn_id))
                    while len(s[PREFIX+'history']) > HISTORY_LIMIT:
                        _, discarded, _ = s[PREFIX+'history'].pop(0)
                        _delete_exports(discarded)
                    _render_result(result, turn_id)


"""Run in your financial_model_code repo root after copying these files there."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
app = ROOT/'app.py'
req = ROOT/'requirements.txt'
for p in (app, req, ROOT/'core.py', ROOT/'database.py', ROOT/'finance_rag_agent.py', ROOT/'finance_chat_widget.py'):
    if not p.is_file():
        raise SystemExit(f'Missing {p.name}. Copy the integration files into the existing repository root first.')
text = app.read_text(encoding='utf-8')
if not re.search(r'^gate\(\)\s*$', text, re.M):
    raise SystemExit('Expected existing gate() call not found. Add the chat call manually after authentication.')
if not re.search(r'^render_finance_chat\(\)\s*$', text, re.M):
    patched = text.rstrip() + '\n\n# Floating private finance assistant (after the password gate).\nfrom finance_chat_widget import render_finance_chat\nrender_finance_chat()\n'
    compile(patched, str(app), 'exec')
    app.write_text(patched, encoding='utf-8')
    print('Updated app.py')
else:
    print('app.py already integrated')
requirements = req.read_text(encoding='utf-8').splitlines()
# Streamlit width="stretch" and keyed containers; existing app already uses width="stretch".
required = {'streamlit':'streamlit>=1.51', 'numpy':'numpy', 'plotly':'plotly>=6.1.1',
            'kaleido':'kaleido>=1.0', 'reportlab':'reportlab', 'sentence-transformers':'sentence-transformers',
            'psycopg':'psycopg[binary]', 'python-dotenv':'python-dotenv', 'tzdata':'tzdata'}
seen = set()
for i, line in enumerate(requirements):
    match = re.match(r'^\s*([A-Za-z0-9_.-]+)', line)
    if not match: continue
    name = match[1].lower().replace('_','-')
    if name not in required: continue
    seen.add(name)
    if line.strip() == name and name in ('streamlit','plotly','kaleido'):
        requirements[i] = required[name]
for name, value in required.items():
    if name not in seen:
        requirements.append(value)
req.write_text('\n'.join(requirements)+'\n', encoding='utf-8')
print('Updated requirements.txt. Install dependencies before running Streamlit.')

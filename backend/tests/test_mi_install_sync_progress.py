import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import mi_sync_progress as sp

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_setup_instala_por_usuario_sem_admin():
    bat = (ROOT / "local-agent/setup.bat").read_text(errors="replace")
    assert "%LOCALAPPDATA%\\Mastermaq\\MI\\app" in bat
    assert "nao deve ser executado como administrador" in bat
    assert "/RL LIMITED" in bat
    assert "install.log" in bat
    assert "Unblock-File" in bat
    for etapa in ("copiar arquivos", "ambiente Python", "dependencias",
                  "Chromium", "inicializacao automatica"):
        assert etapa in bat


def test_progresso_sync_etapas_e_contagens():
    prog = sp.new_progress("s1", "28/11/2026", "28/12/2026")
    sp.apply_line(prog, "hisense", "INFO - [Hisense] Abrindo pagina de login: x")
    assert prog["sources"]["hisense"]["stage"] == "login"
    sp.apply_line(prog, "hisense", "Page 2: extracted 100 orders (total: 173)")
    assert prog["sources"]["hisense"]["found"] == 173
    assert prog["sources"]["hisense"]["page"] == 2
    sp.apply_line(prog, "hq", "[HQ] Concluído: 12 novas, 40 atualizadas, success=True")
    assert prog["sources"]["hq"]["new"] == 12
    assert prog["sources"]["hq"]["updated"] == 40
    assert 0 < sp.percent(prog) < 100
    sp.finish(prog, [])
    assert prog["status"] == "completed"
    assert sp.percent(prog) == 100
    assert prog["events"]


def test_whatsapp_offline_nao_e_silencio():
    cloud = (ROOT / "backend/mi_cloud.py").read_text()
    local = (ROOT / "backend/mi_local_agent.py").read_text()
    assert "o WhatsApp Web " in cloud and "nao abriu" in cloud
    assert '"waiting_for_pc": device is None' in local
    assert "whatsapp_blocker" in local
    page = (ROOT / "frontend/src/pages/MiPage.js").read_text()
    assert "mi-agent-diagnostic" in page
    assert "SyncProgress" in page
    orders = (ROOT / "frontend/src/pages/ServiceOrdersPage.js").read_text()
    assert "SyncProgress" in orders

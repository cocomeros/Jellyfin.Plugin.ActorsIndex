#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from xml.etree import ElementTree

MANIFEST_URL = "https://raw.githubusercontent.com/cocomeros/Jellyfin.Plugin.ActorsIndex/main/manifest.json"
PLUGIN_DLL = "Jellyfin.Plugin.ActorsIndex.dll"
PLUGIN_GUID = "17d0c3ac-c0d1-48d7-ba4e-57cb9dac7fa2"
PLUGIN_DIR_NAME = "ActorsIndex"
PLUGIN_EXTENSIONS = (".dll", ".json", ".png")
MARKER = "<!-- ActorsIndex -->"
INJECTION = '\n    <!-- ActorsIndex --><script src="/ActorsIndex/ui-button.js"></script><!-- /ActorsIndex -->'
WEB_ROOT_CANDIDATES = [
    "/usr/share/jellyfin/web",
    "/usr/lib/jellyfin/web",
    "/usr/lib/jellyfin-web",
    "/opt/jellyfin/web",
    "/var/lib/jellyfin/web",
]


def say(tag, message):
    print(f"[{tag}] {message}", flush=True)


def parse_version(value):
    if not value:
        return None
    match = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?", str(value))
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def version_text(version):
    return ".".join(str(part) for part in version)


def read_defaults():
    values = {}
    path = Path("/etc/default/jellyfin")
    if path.is_file():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key.strip()] = value
    for key in (
        "JELLYFIN_DATA_DIR",
        "JELLYFIN_CONFIG_DIR",
        "JELLYFIN_WEB_DIR",
        "JELLYFIN_USER",
    ):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def run(cmd, timeout=30):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def detect_jellyfin_version():
    for package in ("jellyfin-server", "jellyfin"):
        rc, output, _ = run(["dpkg-query", "-W", "-f=${Version}", package])
        if rc == 0 and output:
            parsed = parse_version(output)
            if parsed:
                return parsed
    return None


def require_root():
    if os.name != "posix" or os.geteuid() == 0:
        return
    sudo = shutil.which("sudo")
    if not sudo:
        say("ERRORE", "Servono i privilegi di root: eseguire lo script con sudo.")
        sys.exit(1)
    say("INFO", "Privilegi di root richiesti: rilancio con sudo...")
    os.execvp(sudo, [sudo, sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])


def chown_path(path, user):
    if os.name != "posix" or not user:
        return
    try:
        import grp
        import pwd

        pw = pwd.getpwnam(user)
        gid = pw.pw_gid
        try:
            gid = grp.getgrnam(user).gr_gid
        except KeyError:
            pass
        os.chown(path, pw.pw_uid, gid)
    except (ImportError, KeyError, PermissionError, OSError):
        pass


def atomic_write_bytes(path, data, mode=None, user=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    fd, temp_name = tempfile.mkstemp(prefix=".actorsindex-", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp_path, mode)
        if user:
            chown_path(temp_path, user)
        os.replace(temp_path, path)
    except Exception:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    if user:
        chown_path(path, user)


def fetch_bytes(url, timeout=25):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "ActorsIndex-Activator/1.0", "Accept": "*/*"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def load_manifest(url):
    payload = json.loads(fetch_bytes(url).decode("utf-8-sig"))
    if isinstance(payload, dict):
        payload = [payload]
    for repo in payload:
        if not isinstance(repo, dict):
            continue
        guid = str(repo.get("guid", "")).lower()
        name = str(repo.get("name", ""))
        if guid != PLUGIN_GUID and name.lower() != "actors index":
            continue
        entries = []
        for item in repo.get("versions") or []:
            if not isinstance(item, dict):
                continue
            version = parse_version(item.get("version"))
            if not version:
                continue
            entries.append(
                {
                    "version": version,
                    "versionText": str(item.get("version") or version_text(version)),
                    "targetAbi": item.get("targetAbi"),
                    "sourceUrl": item.get("sourceUrl"),
                    "checksum": item.get("checksum"),
                    "changelog": item.get("changelog", ""),
                }
            )
        if entries:
            return entries
    raise RuntimeError("Il manifest non contiene il plugin Actors Index")


def select_release(entries, server_version):
    compatible = []
    for entry in entries:
        if server_version is None:
            compatible.append(entry)
            continue
        abi = parse_version(entry.get("targetAbi"))
        if abi is None or abi[:2] == server_version[:2]:
            compatible.append(entry)
    downloadable = [entry for entry in compatible if entry.get("sourceUrl")]
    if not downloadable:
        return None
    return max(downloadable, key=lambda entry: entry["version"])


def read_meta(plugin_dir):
    meta_path = plugin_dir / "meta.json"
    if not meta_path.is_file():
        return {}
    try:
        return json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def find_plugin_dirs(plugins_root):
    found = set()
    if not plugins_root.is_dir():
        return []
    for pattern in (f"*/{PLUGIN_DLL}", f"*/*/{PLUGIN_DLL}"):
        for dll_path in plugins_root.glob(pattern):
            found.add(dll_path.parent)
    return sorted(found, key=lambda path: path.as_posix())


def pick_plugin_dir(dirs):
    if not dirs:
        return None

    def score(path):
        version = parse_version(read_meta(path).get("version")) or (0, 0, 0, 0)
        is_default_name = 1 if path.name == PLUGIN_DIR_NAME else 0
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0
        return (is_default_name, version, mtime)

    return max(dirs, key=score)


def find_web_index(preferred_dir):
    candidates = []
    if preferred_dir:
        candidates.append(Path(preferred_dir))
    for candidate in WEB_ROOT_CANDIDATES:
        candidate_path = Path(candidate)
        if candidate_path not in candidates:
            candidates.append(candidate_path)
    for directory in candidates:
        index = directory / "index.html"
        if index.is_file():
            return index
    return None


def read_network_settings(config_dir):
    port = 8096
    base_url = ""
    network_file = Path(config_dir) / "network.xml"
    if network_file.is_file():
        try:
            root = ElementTree.parse(network_file).getroot()
            port_element = root.find("InternalHttpPort")
            if port_element is not None and port_element.text:
                text = port_element.text.strip()
                if text.isdigit():
                    port = int(text)
            base_element = root.find("BaseUrl")
            if base_element is not None and base_element.text:
                base_url = base_element.text.strip()
        except (OSError, ElementTree.ParseError):
            pass
    if base_url and not base_url.startswith("/"):
        base_url = "/" + base_url
    return port, base_url.rstrip("/")


def install_plugin_zip(source, plugin_dir, jellyfin_user):
    temp_zip = None
    if isinstance(source, (bytes, bytearray)):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
        handle.write(source)
        handle.close()
        temp_zip = Path(handle.name)
        zip_path = temp_zip
    else:
        zip_path = Path(source)

    plugin_dir.mkdir(parents=True, exist_ok=True)
    copied = []
    try:
        with zipfile.ZipFile(zip_path) as archive:
            entries = {}
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if "/" in name.strip("/"):
                    continue
                base_name = Path(name).name
                if base_name in ("", ".", ".."):
                    continue
                if Path(base_name).suffix.lower() not in PLUGIN_EXTENSIONS:
                    continue
                entries[base_name] = info
            if PLUGIN_DLL not in entries:
                raise RuntimeError(f"ZIP non valido: manca {PLUGIN_DLL}")
            for base_name, info in entries.items():
                data = archive.read(info)
                atomic_write_bytes(
                    plugin_dir / base_name, data, mode=0o644, user=jellyfin_user
                )
                copied.append(base_name)
            deps_name = PLUGIN_DLL[:-4] + ".deps.json"
            if deps_name not in entries:
                stale_deps = plugin_dir / deps_name
                if stale_deps.exists():
                    stale_deps.unlink()
                    copied.append(f"-{deps_name} (obsoleto)")
    finally:
        if temp_zip is not None:
            try:
                temp_zip.unlink()
            except OSError:
                pass

    try:
        os.chmod(plugin_dir, 0o755)
    except OSError:
        pass
    chown_path(plugin_dir, jellyfin_user)
    return copied


def inject_index_html(web_index, jellyfin_user):
    raw = web_index.read_bytes()
    html = raw.decode("utf-8")
    if MARKER in html:
        return False
    position = html.lower().rfind("</body>")
    if position < 0:
        raise RuntimeError(f"Tag </body> non trovato in {web_index}")
    patched = html[:position] + INJECTION + "\n" + html[position:]
    mode = stat.S_IMODE(web_index.stat().st_mode)
    atomic_write_bytes(web_index, patched.encode("utf-8"), mode=mode, user=jellyfin_user)
    return True


def ensure_dropin(service, jellyfin_user, web_index):
    if os.name != "posix" or not Path("/run/systemd/system").is_dir():
        return
    unit = service if service.endswith(".service") else service + ".service"
    dropin_dir = Path("/etc/systemd/system") / (unit + ".d")
    dropin_file = dropin_dir / "fix-webroot-perms.conf"
    content = f"[Service]\nExecStartPre=+/bin/chown {jellyfin_user} {web_index}\n"
    if dropin_file.is_file():
        try:
            if dropin_file.read_text(encoding="utf-8") == content:
                say("OK", f"Drop-in systemd già presente: {dropin_file}")
                return
        except OSError:
            pass
    dropin_dir.mkdir(parents=True, exist_ok=True)
    dropin_file.write_text(content, encoding="utf-8")
    os.chmod(dropin_file, 0o644)
    say("OK", f"Drop-in systemd creato: {dropin_file}")
    rc, _, err = run(["systemctl", "daemon-reload"], timeout=30)
    if rc != 0:
        say("AVVISO", f"systemctl daemon-reload fallito: {err}")


def collect_diagnostics(service):
    if not shutil.which("journalctl"):
        return []
    rc, output, _ = run(
        ["journalctl", "-u", service, "--since", "-3 min", "--no-pager", "-n", "400"],
        timeout=20,
    )
    if rc != 0 or not output:
        return []
    interesting = []
    for line in output.splitlines():
        low = line.lower()
        if "actorsindex" in low:
            interesting.append(line)
        elif "plugin" in low and any(
            word in low
            for word in ("error", "fail", "exception", "compatib", "load", "could not", "supported")
        ):
            interesting.append(line)
    if not interesting:
        interesting = [
            line
            for line in output.splitlines()
            if "err" in line.lower() or "warn" in line.lower()
        ]
    return interesting[-15:]


def check_health(base_url, timeout):
    deadline = time.time() + timeout
    first_response = None
    plugin_ok = False
    page_ok = False
    last_error = ""
    while time.time() < deadline:
        try:
            request = urllib.request.Request(
                base_url + "/ActorsIndex/ui-button.js",
                headers={"User-Agent": "ActorsIndex-Activator/1.0"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                body = response.read().decode("utf-8", errors="replace")
                if response.status == 200 and "ai-fab" in body:
                    plugin_ok = True
        except urllib.error.HTTPError as exc:
            if first_response is None:
                first_response = time.time()
            last_error = f"HTTP {exc.code} su /ActorsIndex/ui-button.js"
            if exc.code == 404 and time.time() - first_response > 8:
                break
        except Exception as exc:
            last_error = str(exc)
        if plugin_ok:
            try:
                with urllib.request.urlopen(base_url + "/web/index.html", timeout=5) as response:
                    page = response.read().decode("utf-8", errors="replace")
                    page_ok = MARKER in page or "/ActorsIndex/ui-button.js" in page
            except Exception as exc:
                last_error = str(exc)
                page_ok = False
            if page_ok:
                break
        time.sleep(1.5)
    return plugin_ok, page_ok, last_error


def main():
    parser = argparse.ArgumentParser(
        description="Attiva e ripristina il plugin Actors Index dopo un aggiornamento di Jellyfin."
    )
    parser.add_argument("--zip", dest="plugin_zip", metavar="FILE", help="installa il plugin da uno ZIP locale")
    parser.add_argument("--offline", action="store_true", help="non usare la rete, usa il plugin già installato")
    parser.add_argument("--force-update", action="store_true", help="reinstalla l'ultima release compatibile")
    parser.add_argument("--no-restart", action="store_true", help="non riavviare Jellyfin e salta il controllo finale")
    parser.add_argument("--no-web-inject", action="store_true", help="non modificare index.html")
    parser.add_argument("--web-dir", help="cartella web di Jellyfin (default: /usr/share/jellyfin/web)")
    parser.add_argument("--data-dir", help="cartella dati di Jellyfin (default: /var/lib/jellyfin)")
    parser.add_argument("--service", help="nome del servizio systemd (default: jellyfin)")
    parser.add_argument("--url", help="URL base di Jellyfin per il controllo finale")
    parser.add_argument("--timeout", type=int, default=60, help="attesa massima in secondi per l'avvio (default: 60)")
    parser.add_argument("--manifest-url", default=MANIFEST_URL, help="URL alternativo del manifest")
    args = parser.parse_args()

    require_root()

    defaults = read_defaults()
    data_dir = Path(args.data_dir or defaults.get("JELLYFIN_DATA_DIR") or "/var/lib/jellyfin")
    config_dir = Path(defaults.get("JELLYFIN_CONFIG_DIR") or "/etc/jellyfin")
    web_preferred = args.web_dir or defaults.get("JELLYFIN_WEB_DIR")
    jellyfin_user = defaults.get("JELLYFIN_USER") or "jellyfin"
    service = args.service or "jellyfin"
    plugins_root = data_dir / "plugins"

    server_version = detect_jellyfin_version()
    if server_version:
        say("INFO", f"Jellyfin rilevato: v{version_text(server_version)}")
    else:
        say("AVVISO", "Versione di Jellyfin non rilevata: proseguo comunque.")

    plugin_dirs = find_plugin_dirs(plugins_root)
    if len(plugin_dirs) > 1:
        say(
            "AVVISO",
            "Trovate più copie del plugin: "
            + ", ".join(str(path) for path in plugin_dirs)
            + " (verrà usata quella più recente).",
        )
    plugin_dir = pick_plugin_dir(plugin_dirs) or (plugins_root / PLUGIN_DIR_NAME)
    dll_exists = (plugin_dir / PLUGIN_DLL).is_file()
    installed_version = parse_version(read_meta(plugin_dir).get("version"))

    if dll_exists and installed_version:
        say("INFO", f"Plugin installato: v{version_text(installed_version)} in {plugin_dir}")
    elif dll_exists:
        say("INFO", f"Plugin presente senza meta.json valido in {plugin_dir}")
    else:
        say("INFO", f"Plugin non installato in {plugin_dir}")

    install_needed = args.plugin_zip is not None
    release = None

    if args.plugin_zip:
        zip_path = Path(args.plugin_zip)
        if not zip_path.is_file():
            say("ERRORE", f"ZIP non trovato: {zip_path}")
            return 1
        say("INFO", f"Installo il plugin dallo ZIP locale: {zip_path}")
    elif args.offline:
        if not dll_exists:
            say("ERRORE", "Modalità offline ma il plugin non è installato.")
            return 1
        say("INFO", "Modalità offline: uso il plugin già installato.")
    else:
        try:
            entries = load_manifest(args.manifest_url)
            release = select_release(entries, server_version)
            if release is None:
                if not dll_exists:
                    version_label = (
                        version_text(server_version) if server_version else "sconosciuta"
                    )
                    say(
                        "ERRORE",
                        f"Nessuna release del plugin compatibile con Jellyfin v{version_label}.",
                    )
                    return 1
                say(
                    "AVVISO",
                    "Nessuna release compatibile nel manifest: uso il plugin già installato.",
                )
            else:
                say(
                    "INFO",
                    f"Ultima release compatibile: v{release['versionText']} (targetAbi {release.get('targetAbi')})",
                )
                if (
                    not dll_exists
                    or installed_version is None
                    or release["version"] > installed_version
                    or args.force_update
                ):
                    install_needed = True
                elif release["version"] < installed_version:
                    say(
                        "OK",
                        f"Il plugin installato (v{version_text(installed_version)}) è più recente del manifest.",
                    )
                else:
                    say("OK", f"Il plugin è già aggiornato (v{version_text(installed_version)}).")
        except Exception as exc:
            if not dll_exists:
                say("ERRORE", f"Impossibile scaricare il manifest e plugin assente: {exc}")
                return 1
            say(
                "AVVISO",
                f"Impossibile verificare gli aggiornamenti ({exc}): uso il plugin installato.",
            )

    if install_needed:
        try:
            if args.plugin_zip:
                copied = install_plugin_zip(args.plugin_zip, plugin_dir, jellyfin_user)
            else:
                say(
                    "INFO",
                    f"Scarico e installo v{release['versionText']}...",
                )
                zip_bytes = fetch_bytes(release["sourceUrl"])
                checksum = release.get("checksum")
                if checksum:
                    digest = hashlib.md5(zip_bytes).hexdigest()
                    if digest.lower() != str(checksum).lower():
                        raise RuntimeError(
                            f"checksum MD5 non valido (atteso {checksum}, calcolato {digest})"
                        )
                copied = install_plugin_zip(zip_bytes, plugin_dir, jellyfin_user)
            say("OK", f"File installati in {plugin_dir}: {', '.join(copied)}")
            if not args.plugin_zip:
                installed_version = parse_version(read_meta(plugin_dir).get("version"))
                if installed_version:
                    say("OK", f"Plugin aggiornato a v{version_text(installed_version)}")
        except Exception as exc:
            if not dll_exists and args.plugin_zip:
                say("ERRORE", f"Installazione del plugin fallita: {exc}")
                return 1
            say("AVVISO", f"Installazione non riuscita ({exc}).")
            if not dll_exists:
                say("ERRORE", "Nessuna copia funzionante del plugin disponibile.")
                return 1

    meta = read_meta(plugin_dir)
    meta_version = parse_version(meta.get("version"))
    meta_abi = parse_version(meta.get("targetAbi"))
    if server_version and meta_abi and meta_abi[:2] != server_version[:2]:
        say(
            "AVVISO",
            f"Attenzione: il plugin dichiara targetAbi {meta.get('targetAbi')} ma Jellyfin è v{version_text(server_version)}.",
        )

    web_index = find_web_index(web_preferred)
    if web_index is None:
        if args.no_web_inject:
            web_index = None
        else:
            say(
                "ERRORE",
                "index.html di Jellyfin non trovato. Usa --web-dir per indicare la cartella web.",
            )
            return 1

    if web_index is not None and not args.no_web_inject:
        try:
            changed = inject_index_html(web_index, jellyfin_user)
            if changed:
                say("OK", f"Pulsante flottante iniettato in {web_index}")
            else:
                say("OK", f"Pulsante flottante già presente in {web_index}")
        except Exception as exc:
            say("ERRORE", f"Iniezione in index.html fallita: {exc}")
            return 1
        ensure_dropin(service, jellyfin_user, web_index)

    if args.no_restart:
        say("INFO", "Riavvio saltato (--no-restart): riavvia Jellyfin per completare l'attivazione.")
        say(
            "OK",
            f"Attivazione file completata: plugin v{version_text(meta_version) if meta_version else '?'} in {plugin_dir}",
        )
        return 0

    if os.name != "posix" or not shutil.which("systemctl") or not Path("/run/systemd/system").is_dir():
        say("AVVISO", "systemd non disponibile: riavvia Jellyfin manualmente.")
        return 0

    rc, _, err = run(["systemctl", "restart", service], timeout=120)
    if rc != 0:
        say("ERRORE", f"Riavvio del servizio {service} fallito: {err}")
        return 1
    say("OK", f"Servizio {service} riavviato, verifico il caricamento del plugin...")

    if args.url:
        base_url = args.url.rstrip("/")
    else:
        port, base_path = read_network_settings(config_dir)
        base_url = f"http://127.0.0.1:{port}{base_path}"

    plugin_ok, page_ok, last_error = check_health(base_url, max(5, args.timeout))
    if not plugin_ok:
        say("ERRORE", f"Il plugin non risponde su {base_url}/ActorsIndex/ui-button.js ({last_error})")
        diagnostics = collect_diagnostics(service)
        if diagnostics:
            print("Ultime righe rilevanti dai log di Jellyfin:", flush=True)
            for line in diagnostics:
                print("  " + line, flush=True)
        say(
            "AVVISO",
            "Se Jellyfin è stato appena aggiornato, la release del plugin per questa versione potrebbe non esistere ancora: attendi la nuova release GitHub e rilancia lo script.",
        )
        return 2

    say("OK", f"Plugin caricato e operativo (endpoint verificato: {base_url}/ActorsIndex/ui-button.js)")
    if page_ok:
        say("OK", "Pagina web con pulsante flottante servita correttamente.")
    else:
        say("AVVISO", "Il plugin risponde ma la pagina web servita non contiene ancora il pulsante: ricarica con Ctrl+F5.")
    say("OK", "Attivazione completata. Se il pulsante non appare, ricarica il browser con Ctrl+F5.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Fixed Pi operator check for the mapped home-proxy-gateway deployment."""

from __future__ import annotations

import gzip
import hashlib
import http.cookiejar
import io
import ipaddress
import json
import os
import pwd
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

REPO = Path("/opt/projects/home-proxy-gateway")
STACK = Path("/home/roman/Documents/vpn/gateway-stack")
STATE = Path("/var/lib/byedpi-rotator")
BACKUPS = Path("/home/roman/gateway-baselines")
# Reviewed installation layout and test harness from the gateway checkout.
BASE = "c41c606f32c17f79d9fdf9ba872932a22fe7de83"
DIRECTORIES = {
    "byedpi-rotator",
    "foreign-proxy",
    "warp-proxy",
    "zapret-proxy",
    "status-web",
    "experimental-proxy",
    "systemd",
}
ROOT_FILES = {
    "compose.yaml",
    "compose.experimental.yaml",
    "panel_api.py",
    "status_control.py",
    "home-proxy.nft",
    "private-domains.json",
    "warp-services-domains.json",
    "telegram-ranges.json",
}
DOMAINS = {
    "youtube": "www.youtube.com",
    "preply": "preply.com",
    "rutracker": "rutracker.org",
}
OUTBOUNDS = {
    "blocked",
    "direct",
    "warp-services",
    "warp-foreign",
    "do-private",
    "zapret2",
    "byedpi",
}


class BaselineError(RuntimeError):
    """A safe, operator-facing reason that evidence could not be verified."""


def require(condition: bool, message: str) -> None:
    """Fail closed without disclosing raw configuration or command output."""
    if not condition:
        raise BaselineError(message)


def digest(data: bytes) -> str:
    """Fingerprint a captured file."""
    return hashlib.sha256(data).hexdigest()


def git(*args: str) -> bytes:
    """Read immutable objects in the registered source checkout."""
    return subprocess.check_output(
        ["/usr/bin/git", "-c", f"safe.directory={REPO}", "-C", str(REPO), *args],
        timeout=20,
        stderr=subprocess.DEVNULL,
    )


def mapped(name: str) -> bool:
    """Identify versioned files mapped to the gateway installation."""
    return name in ROOT_FILES or name.split("/", 1)[0] in DIRECTORIES


def deployed(name: str) -> Path:
    """Map a reviewed relative source path to its live file."""
    if name.startswith("systemd/"):
        return Path("/etc/systemd/system") / Path(name).name
    if name.startswith("byedpi-rotator/"):
        return Path("/opt") / name
    return STACK / name


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep panel login data and cookies on the configured LAN endpoint."""

    def redirect_request(self, *args: object) -> None:
        """Reject redirects for every read and login request."""
        return None


class Panel:
    """Use the installed dashboard operator account for read-only panel queries."""

    def __init__(self) -> None:
        """Authenticate through the panel's CSRF and cookie flow."""
        access = json.loads((STACK / "access.json").read_bytes())
        url = urllib.parse.urlsplit(access["url"])
        host = ipaddress.IPv4Address(url.hostname)
        require(
            url.scheme == "http"
            and url.port == 2053
            and url.path.rstrip("/") == "/gateway"
            and not url.username
            and not url.password
            and not url.query
            and not url.fragment
            and host.is_private
            and not host.is_loopback
            and not host.is_link_local,
            "Expected the installed LAN panel address.",
        )
        self.url = f"http://{host}:2053/gateway/"
        self.status_url = f"http://{host}:9180/api/status"
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect(),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.csrf = ""
        self.refresh_token()
        login = self.request("login", {k: access[k] for k in ("username", "password")})
        require(login.get("success") is True, "Panel login failed.")
        self.refresh_token()

    def refresh_token(self) -> None:
        """Refresh the panel session's CSRF token."""
        reply = self.request("csrf-token")
        value = reply.get("obj")
        self.csrf = (
            value.get("token") if isinstance(value, dict) else value
        ) or reply.get("token", "")

    def request(self, path: str, data: dict | None = None) -> dict:
        """Request one fixed panel endpoint with a bounded response."""
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(
            self.url + path, data=body, headers={"X-CSRF-Token": self.csrf}
        )
        with self.client.open(req, timeout=10) as response:
            return json.loads(response.read(4 * 1024 * 1024))


def snapshot(panel: Panel) -> tuple[dict, dict]:
    """Cross-check dashboard selections with stored pins and effective route tests."""
    settings = panel.request("panel/api/xray/", {})
    routing = json.loads(settings["obj"])["xraySetting"]["routing"]
    state = {"routing.json": routing}
    for name in ("overrides.json", "active.json", "maintenance-settings.json"):
        state[name] = json.loads((STATE / name).read_bytes())
    with panel.client.open(panel.status_url, timeout=10) as response:
        dashboard = json.loads(response.read(4 * 1024 * 1024))
    status = dashboard["byedpi"]
    pins = state["overrides.json"]
    require(
        status["stale"] is False and status["overrides"] == pins,
        "Dashboard status is stale or disagrees with saved Manual pins.",
    )
    require(set(pins) <= DOMAINS.keys(), "Unrecognized pinned service.")
    inbound = next(
        i["tag"]
        for i in panel.request("panel/api/inbounds/list")["obj"]
        if i["port"] == 1080
    )
    routes = {}
    for service, domain in DOMAINS.items():
        route = status["routes"][service]
        require(
            route in OUTBOUNDS and pins.get(service, route) == route,
            f"{service} route and Manual pin disagree.",
        )
        for protocol in ("tcp", "udp"):
            reply = panel.request(
                "panel/api/xray/routeTest",
                {
                    "domain": domain,
                    "port": "443",
                    "network": protocol,
                    "inboundTag": inbound,
                },
            )
            tag = reply["obj"]["outboundTag"]
            require(
                tag in OUTBOUNDS and (protocol != "tcp" or tag == route),
                f"{service} {protocol} route test disagrees with the dashboard.",
            )
            routes[f"{service}/{protocol}"] = tag
    return state, {
        "routes": routes,
        "manual": sorted(pins),
        "warp_profiles_sha256": [
            digest(d["active_profile"].encode())
            for d in (dashboard, dashboard["foreign"])
        ],
        "dpi_strategy_sha256": digest(status["strategy"].encode()),
    }


def archive(files: dict[str, bytes]) -> tuple[str, str]:
    """Publish a private, content-addressed backup after verifying every payload."""
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    require(
        not BACKUPS.is_symlink()
        and BACKUPS.stat().st_uid == os.getuid()
        and BACKUPS.stat().st_mode & 0o777 == 0o700,
        "Backup directory must be operator-owned and mode 0700.",
    )
    manifest = "".join(
        f"{digest(blob)}  {name}\n" for name, blob in sorted(files.items())
    ).encode()
    name = "verified-" + digest(manifest) + ".tar.gz"
    destination = BACKUPS / name
    payloads = {**files, "SHA256SUMS": manifest}

    def verify(path: Path) -> None:
        require(
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_uid == os.getuid()
            and path.stat().st_mode & 0o777 == 0o600,
            "Backup must be operator-owned and mode 0600.",
        )
        with gzip.open(path, "rb") as stream:
            while stream.read(1024 * 1024):
                pass  # Read through the gzip trailer to validate its CRC.
        with tarfile.open(path, "r:gz") as reader:
            members = reader.getmembers()
            require(
                len(members) == len(payloads)
                and set(reader.getnames()) == set(payloads),
                "Backup inventory mismatch.",
            )
            for member in members:
                expected = payloads[member.name]
                require(
                    member.isfile()
                    and member.size == len(expected)
                    and reader.extractfile(member).read() == expected,
                    "Backup integrity mismatch.",
                )

    if not destination.exists():
        with tempfile.TemporaryDirectory(dir=BACKUPS) as temporary:
            candidate = Path(temporary) / "backup"
            with tarfile.open(candidate, "w:gz") as writer:
                for key, blob in sorted(payloads.items()):
                    info = tarfile.TarInfo(key)
                    info.mode, info.size = 0o600, len(blob)
                    writer.addfile(info, io.BytesIO(blob))
            candidate.chmod(0o600)
            verify(candidate)
            try:
                os.link(candidate, destination)
            except FileExistsError:
                pass
    verify(destination)
    return name, digest(destination.read_bytes())


def source_checks(files: dict[str, bytes], head: str) -> dict:
    """Test the deployed source overlay without access to operator files or network."""
    require(
        not git(
            "diff",
            "--name-only",
            BASE,
            head,
            "--",
            ".github/workflows/checks.yml",
            "scripts",
            "tests",
        ),
        "Gateway verification commands changed; review the test harness.",
    )
    checkout_matches = head == BASE
    tree = git("ls-tree", "-r", BASE).decode().splitlines()
    current_paths = set(git("ls-tree", "-r", "--name-only", head).decode().splitlines())
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        known = set()
        for row in tree:
            meta, name = row.split("\t", 1)
            mode, kind, oid = meta.split()
            require(
                kind == "blob" and mode in {"100644", "100755"},
                "Unexpected source fixture entry.",
            )
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if mapped(name):
                known.add(name)
                blob = deployed(name).read_bytes()
                files[name] = blob
                if blob != git("cat-file", "blob", oid):
                    checkout_matches = False
            else:
                blob = git("cat-file", "blob", oid)
            path.write_bytes(blob)
            path.chmod(0o755 if mode == "100755" else 0o644)
        require(
            not any(
                mapped(name) and deployed(name).exists()
                for name in current_paths - known
            ),
            "Installed gateway layout changed; review its source and test mapping.",
        )
        commands = [["python3", "-I", "scripts/check_source.py"]]
        for pattern, prefix in (
            ("test_*.py", ["python3", "-I"]),
            ("test_*.js", ["node", "--test"]),
        ):
            tests = sorted((root / "tests").glob(pattern))
            require(bool(tests), "Source baseline has no matching tests.")
            commands.extend([*prefix, f"tests/{p.name}"] for p in tests)
        box = [
            "/usr/bin/bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--setenv",
            "PATH",
            "/usr/local/bin:/usr/bin",
            "--setenv",
            "HOME",
            "/tmp",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
        ]
        # Match the reviewed gateway CI dependency. Only the package installer
        # gets network access, without the checkout, home or panel credentials.
        deps = root / ".dashboard-test-deps"
        deps.mkdir()
        setup = [
            *box,
            "--share-net",
            "--ro-bind",
            "/etc/resolv.conf",
            "/etc/resolv.conf",
            "--ro-bind",
            "/etc/ssl/certs",
            "/etc/ssl/certs",
            "--bind",
            str(deps),
            "/deps",
            "--chdir",
            "/deps",
            "/usr/bin/npm",
            "install",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--prefix",
            "/deps",
            "jsdom@26.1.0",
        ]
        require(
            subprocess.run(
                setup,
                timeout=180,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0,
            "Could not prepare the gateway dashboard test dependency (jsdom 26.1.0).",
        )
        box.extend(
            [
                "--ro-bind",
                temporary,
                "/work",
                "--chdir",
                "/work",
                "--setenv",
                "NODE_PATH",
                "/work/.dashboard-test-deps/node_modules",
            ]
        )
        for command in commands:
            result = subprocess.run(
                [*box, *command],
                timeout=120,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            require(
                result.returncode == 0,
                "Isolated source check failed: " + " ".join(command),
            )
    return {
        "source_base": BASE,
        "exact_checkout_tested": checkout_matches,
        "source_checks": [" ".join(command) for command in commands],
        "source_manifest_sha256": digest(
            json.dumps({k: digest(v) for k, v in sorted(files.items())}).encode()
        ),
    }


def verify(head: str) -> dict:
    """Collect and recheck one Pi baseline; expose only sanitized evidence."""
    require(
        os.getuid() != 0 and pwd.getpwuid(os.getuid()).pw_name == "roman",
        "Run the installed baseline verifier as the Pi gateway operator.",
    )
    require(
        bool(re.fullmatch(r"[a-f0-9]{40}", head))
        and git("rev-parse", "HEAD").decode().strip() == head,
        "Registered gateway checkout changed.",
    )
    exit_ip = subprocess.check_output(
        [
            "/usr/bin/curl",
            "--noproxy",
            "*",
            "-4fsS",
            "--interface",
            "awg0",
            "--max-time",
            "12",
            "--max-filesize",
            "64",
            "https://api.ipify.org",
        ],
        timeout=15,
        stderr=subprocess.DEVNULL,
    )
    expected_exit = json.loads((STACK / "gateway-state.json").read_bytes())[
        "telegram_proxy"
    ]["expected_exit"]
    require(
        ipaddress.IPv4Address(exit_ip.decode().strip())
        == ipaddress.IPv4Address(expected_exit),
        "Private tunnel exit check failed.",
    )
    live_binaries = {
        "byedpi": digest(Path("/usr/local/bin/ciadpi").read_bytes()),
        "zapret2": digest(
            (STACK / "zapret-proxy/release/binaries/linux-arm64/nfqws2").read_bytes()
        ),
    }
    files = {}
    source = source_checks(files, head)
    require(
        all(deployed(name).read_bytes() == value for name, value in files.items()),
        "Gateway source changed during verification.",
    )
    panel = Panel()
    state, live = snapshot(panel)
    files.update(
        {
            "state/" + key: json.dumps(value, sort_keys=True).encode()
            for key, value in state.items()
        }
    )
    name, checksum = archive(files)
    require(
        snapshot(panel) == (state, live),
        "Live configuration changed during verification; retry.",
    )
    return {
        **live,
        **source,
        "tunnel_exit_verified": True,
        "dpi_binary_sha256": live_binaries,
        "backup": name,
        "backup_sha256": checksum,
        "checked_at": datetime.now(UTC).isoformat(),
    }


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(verify(sys.argv[1])))
    except BaselineError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f"Gateway baseline evidence unavailable ({type(error).__name__}).")

"""3x-ui Panel API client (v3.x API Token Bearer native + legacy v2 fallback).

Supports automated provisioning, live panel URI retrieval & custom Host/SNI rebuilding,
1-click renewals, traffic inspection, enable/disable, traffic reset, and client deletion.
"""
from __future__ import annotations

import base64
import json
import logging
import secrets
import threading
import time
from typing import Any
from urllib.parse import quote, urlencode

import requests

logger = logging.getLogger(__name__)


class XuiError(RuntimeError):
    """Raised when a 3x-ui panel API operation fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def build_proxy_uri(
    *,
    protocol: str,
    client_id: str,
    email: str,
    host: str,
    port: int,
    network: str = "tcp",
    security: str = "none",
    sni: str = "",
    ws_host: str = "",
    path: str = "",
    alpn: str = "",
    fp: str = "chrome",
    pbk: str = "",
    sid: str = "",
    flow: str = "",
    remark: str = "",
) -> str:
    """Build a ready-to-import VLESS, VMess, or Trojan client URI."""
    proto = (protocol or "vless").strip().lower()
    h = (host or "").strip()
    p = int(port or 443)
    net = (network or "tcp").strip().lower()
    sec = (security or "none").strip().lower()
    tag = quote((remark or email or "Global_eSIM").strip()[:80], safe="")
    clean_path = (path or "").strip()
    if clean_path and net != "grpc" and not clean_path.startswith("/"):
        clean_path = "/" + clean_path

    if sec == "none" and p == 443 and net in ("ws", "grpc", "httpupgrade", "xhttp"):
        sec = "tls"

    eff_sni = (sni or (h if sec in ("tls", "reality") else "")).strip()
    eff_ws_host = (ws_host or eff_sni or h).strip()

    if proto == "vmess":
        vm_obj: dict[str, Any] = {
            "v": "2",
            "ps": (remark or email or "Global_eSIM")[:80],
            "add": h,
            "port": p,
            "id": client_id,
            "aid": 0,
            "scy": "auto",
            "net": net,
            "type": "none",
            "host": eff_ws_host if net in ("ws", "httpupgrade", "xhttp") else "",
            "path": clean_path,
            "tls": "tls" if sec in ("tls", "reality") else "",
            "sni": eff_sni if sec in ("tls", "reality") else "",
            "alpn": alpn or "",
            "fp": fp or "chrome",
        }
        raw_b64 = base64.b64encode(json.dumps(vm_obj, separators=(",", ":")).encode("utf-8")).decode("ascii")
        return f"vmess://{raw_b64}"

    q: dict[str, str] = {"type": net, "security": sec}
    if proto == "vless":
        q["encryption"] = "none"
        if flow:
            q["flow"] = flow
    if sec in ("tls", "reality"):
        if eff_sni:
            q["sni"] = eff_sni
        if fp:
            q["fp"] = fp
        if alpn:
            q["alpn"] = alpn
    if sec == "reality":
        if pbk:
            q["pbk"] = pbk
        if sid:
            q["sid"] = sid
    if net in ("ws", "httpupgrade", "xhttp", "grpc"):
        if net == "grpc":
            if clean_path:
                q["serviceName"] = clean_path.lstrip("/")
        else:
            if clean_path:
                q["path"] = clean_path
            if eff_ws_host:
                q["host"] = eff_ws_host

    qs = urlencode(q)
    if proto == "trojan":
        return f"trojan://{quote(client_id, safe='')}@{h}:{p}?{qs}#{tag}"
    return f"vless://{quote(client_id, safe='')}@{h}:{p}?{qs}#{tag}"


class XuiClient:
    """Thread-safe synchronous client for 3x-ui Panel API v3.x (API Token Bearer native, v2 fallback)."""

    def __init__(
        self,
        base_url: str = "",
        username: str = "",
        password: str = "",
        api_token: str = "",
        timeout: int = 12,
    ) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._timeout = max(5, int(timeout))
        self._ver = 0
        self.base_url = ""
        self.username = ""
        self.password = ""
        self.api_token = ""
        self.update_config(base_url, username, password, api_token)

    @property
    def auth_mode(self) -> str:
        with self._lock:
            if self.base_url and self.api_token:
                return "token"
            if self.base_url and self.username and self.password:
                return "login"
            return "none"

    @property
    def configured(self) -> bool:
        return self.auth_mode != "none"

    def update_config(
        self, base_url: str, username: str = "", password: str = "", api_token: str = ""
    ) -> None:
        clean_u = (base_url or "").strip().rstrip("/")
        if clean_u and not clean_u.startswith(("http://", "https://")):
            clean_u = "https://" + clean_u
        tok = (api_token or "").strip()
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        with self._lock:
            self.base_url = clean_u
            self.username = (username or "").strip()
            self.password = (password or "").strip()
            self.api_token = tok
            self._ver += 1

    def _session(self, ver: int) -> requests.Session:
        sess = getattr(self._local, "session", None)
        s_ver = getattr(self._local, "ver", -1)
        if sess is None or s_ver != ver:
            if sess is not None:
                try:
                    sess.close()
                except Exception:  # noqa: BLE001
                    pass
            sess = requests.Session()
            sess.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
            self._local.session = sess
            self._local.ver = ver
            self._local.logged_ver = -1
        return sess

    def _login_thread_session(
        self, sess: requests.Session, base_url: str, username: str, password: str, ver: int
    ) -> None:
        try:
            resp = sess.post(
                f"{base_url}/login",
                json={"username": username, "password": password},
                timeout=self._timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise XuiError(f"3x-ui login network error: {type(exc).__name__}") from None
        if resp.status_code != 200:
            raise XuiError(f"3x-ui login HTTP {resp.status_code}", status_code=resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise XuiError("3x-ui login returned non-JSON (check Panel URL subpath)") from exc
        if not isinstance(data, dict) or not data.get("success"):
            raise XuiError(
                str((data or {}).get("msg") or "3x-ui login failed (wrong username/password or 2FA enabled)")
            )
        self._local.logged_ver = ver

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        retry_auth: bool = True,
    ) -> Any:
        with self._lock:
            base_url, username, password, api_token, ver = (
                self.base_url,
                self.username,
                self.password,
                self.api_token,
                self._ver,
            )
        if not base_url or (not api_token and not (username and password)):
            raise XuiError("3x-ui Panel URL + API Token not configured")

        sess = self._session(ver)
        req_headers: dict[str, str] = {}
        if api_token:
            req_headers["Authorization"] = f"Bearer {api_token}"
        elif getattr(self._local, "logged_ver", -1) != ver:
            self._login_thread_session(sess, base_url, username, password, ver)

        url = f"{base_url}{path}"
        try:
            m_up = method.upper()
            if m_up == "GET":
                resp = sess.get(url, headers=req_headers, timeout=self._timeout, allow_redirects=False)
            elif m_up == "DELETE":
                resp = sess.delete(url, headers=req_headers, timeout=self._timeout, allow_redirects=False)
            else:
                resp = sess.post(
                    url,
                    json=payload if payload is not None else {},
                    headers=req_headers,
                    timeout=self._timeout,
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            raise XuiError(f"3x-ui network error: {type(exc).__name__}") from None

        if resp.status_code in (301, 302, 303, 307, 308, 401, 403):
            if api_token:
                raise XuiError(
                    f"3x-ui API Token rejected (HTTP {resp.status_code}) — check Settings → Security → API Token (admin scope)",
                    status_code=resp.status_code,
                )
            if retry_auth:
                self._local.logged_ver = -1
                self._login_thread_session(sess, base_url, username, password, ver)
                return self._request(method, path, payload=payload, retry_auth=False)
            raise XuiError(f"3x-ui auth failed (HTTP {resp.status_code})", status_code=resp.status_code)

        if resp.status_code >= 400:
            err_msg = f"3x-ui HTTP {resp.status_code} on {path}"
            try:
                j_err = resp.json()
                if isinstance(j_err, dict) and j_err.get("msg"):
                    err_msg = f"3x-ui HTTP {resp.status_code}: {j_err['msg']}"
            except ValueError:
                pass
            raise XuiError(err_msg, status_code=resp.status_code)

        try:
            data = resp.json()
        except ValueError as exc:
            if not api_token and retry_auth:
                self._local.logged_ver = -1
                self._login_thread_session(sess, base_url, username, password, ver)
                return self._request(method, path, payload=payload, retry_auth=False)
            raise XuiError("3x-ui returned invalid JSON (check Panel URL subpath)") from exc

        if isinstance(data, dict) and data.get("success") is False:
            msg = str(data.get("msg") or "3x-ui operation failed")
            if not api_token and "login" in msg.lower() and retry_auth:
                self._local.logged_ver = -1
                return self._request(method, path, payload=payload, retry_auth=False)
            raise XuiError(msg)
        return data

    def _is_404(self, exc: XuiError) -> bool:
        return exc.status_code == 404 or "HTTP 404" in str(exc)

    def test_connection(self) -> tuple[bool, str]:
        mode_lbl = "API Token (Bearer)" if self.auth_mode == "token" else "Legacy Login"
        try:
            data = self._request("GET", "/panel/api/inbounds/list")
            objs = data.get("obj") if isinstance(data, dict) else None
            api_ver = "v2"
            client_total = None
            try:
                c_res = self._request("GET", "/panel/api/clients/list/paged?page=1&pageSize=1")
                if isinstance(c_res, dict) and c_res.get("success") is not False:
                    api_ver = "v3.x"
                    c_obj = c_res.get("obj")
                    if isinstance(c_obj, dict) and c_obj.get("total") is not None:
                        client_total = int(c_obj["total"])
            except XuiError:
                pass

            if not isinstance(objs, list):
                return True, f"Connected via {mode_lbl} [API {api_ver}] (0 inbounds)."
            hdr = f"Connected via {mode_lbl} [API {api_ver}]! Inbounds: {len(objs)}"
            if client_total is not None:
                hdr += f" · Clients: {client_total}"
            lines = [hdr]
            for ib in objs[:12]:
                if isinstance(ib, dict):
                    ib_id = ib.get("id")
                    pr = str(ib.get("protocol") or "?").lower()
                    pt = ib.get("port")
                    rm = str(ib.get("remark") or "")[:20]
                    lines.append(f"• ID {ib_id}: {pr} :{pt} ({rm})")
            return True, "\n".join(lines)
        except Exception as exc:  # noqa: BLE001
            return False, f"[{mode_lbl}] {str(exc)[:220]}"

    def get_inbound_meta(self, inbound_id: int) -> dict[str, Any]:
        ib_id = int(inbound_id)
        try:
            single = self._request("GET", f"/panel/api/inbounds/get/{ib_id}")
            obj = single.get("obj") if isinstance(single, dict) else None
            if isinstance(obj, dict) and int(obj.get("id") or 0) == ib_id:
                return obj
        except XuiError:
            pass
        data = self._request("GET", "/panel/api/inbounds/list")
        objs = data.get("obj") if isinstance(data, dict) else None
        if isinstance(objs, list):
            for ib in objs:
                if isinstance(ib, dict) and int(ib.get("id") or 0) == ib_id:
                    return ib
        return {}

    def _extract_stream_params(
        self,
        meta: dict[str, Any],
        *,
        protocol: str = "vless",
        port: int = 443,
        network: str = "",
        security: str = "",
        sni: str = "",
        path: str = "",
        alpn: str = "",
        fp: str = "",
        pbk: str = "",
        sid: str = "",
    ) -> dict[str, Any]:
        meta_proto = str(meta.get("protocol") or "").strip().lower()
        proto = meta_proto if meta_proto in ("vless", "vmess", "trojan") else (protocol or "vless").strip().lower()
        eff_port = int(port or meta.get("port") or 443)

        stream_raw = meta.get("streamSettings") or "{}"
        try:
            stream = (
                json.loads(stream_raw)
                if isinstance(stream_raw, str)
                else (stream_raw if isinstance(stream_raw, dict) else {})
            )
        except ValueError:
            stream = {}

        eff_net = (network or stream.get("network") or "tcp").strip().lower()
        eff_sec = (security or stream.get("security") or "none").strip().lower()

        tls_cfg = stream.get("tlsSettings") if isinstance(stream.get("tlsSettings"), dict) else {}
        tls_sub = tls_cfg.get("settings") if isinstance(tls_cfg.get("settings"), dict) else {}
        real_cfg = stream.get("realitySettings") if isinstance(stream.get("realitySettings"), dict) else {}
        real_sub = real_cfg.get("settings") if isinstance(real_cfg.get("settings"), dict) else {}

        real_snis = real_cfg.get("serverNames") if isinstance(real_cfg.get("serverNames"), list) else []
        eff_sni = (
            sni
            or tls_cfg.get("serverName")
            or real_sub.get("serverName")
            or (str(real_snis[0]) if real_snis else "")
            or ""
        ).strip()
        eff_fp = (fp or real_sub.get("fingerprint") or tls_sub.get("fingerprint") or tls_cfg.get("fingerprint") or "chrome").strip()
        alpn_list = tls_cfg.get("alpn")
        eff_alpn = (alpn or (",".join(str(x) for x in alpn_list) if isinstance(alpn_list, list) else "")).strip()
        eff_pbk = (pbk or real_sub.get("publicKey") or real_cfg.get("publicKey") or "").strip()
        sids = real_cfg.get("shortIds") if isinstance(real_cfg.get("shortIds"), list) else []
        eff_sid = (sid or (str(sids[0]) if sids else "")).strip()

        ws_set = stream.get("wsSettings") if isinstance(stream.get("wsSettings"), dict) else {}
        ws_hdrs = ws_set.get("headers") if isinstance(ws_set.get("headers"), dict) else {}
        hu_set = stream.get("httpupgradeSettings") if isinstance(stream.get("httpupgradeSettings"), dict) else {}
        xh_set = stream.get("xhttpSettings") if isinstance(stream.get("xhttpSettings"), dict) else {}
        gr_set = stream.get("grpcSettings") if isinstance(stream.get("grpcSettings"), dict) else {}

        eff_ws_host = str(
            sni or ws_set.get("host") or ws_hdrs.get("Host") or hu_set.get("host") or xh_set.get("host") or ""
        ).strip()
        eff_path = (path or "").strip()
        if not eff_path:
            if eff_net == "ws":
                eff_path = str(ws_set.get("path") or "/")
            elif eff_net == "grpc":
                eff_path = str(gr_set.get("serviceName") or "")
            elif eff_net == "httpupgrade":
                eff_path = str(hu_set.get("path") or "/")
            elif eff_net == "xhttp":
                eff_path = str(xh_set.get("path") or "/")

        eff_flow = ""
        if proto == "vless" and eff_net == "tcp" and eff_sec in ("reality", "tls"):
            try:
                ib_set = (
                    json.loads(meta.get("settings") or "{}")
                    if isinstance(meta.get("settings"), str)
                    else (meta.get("settings") or {})
                )
                for c_ex in (ib_set.get("clients") or []):
                    if isinstance(c_ex, dict) and c_ex.get("flow"):
                        eff_flow = str(c_ex["flow"]).strip()
                        break
            except ValueError:
                pass

        return {
            "protocol": proto,
            "port": eff_port,
            "network": eff_net,
            "security": eff_sec,
            "sni": eff_sni,
            "ws_host": eff_ws_host,
            "path": eff_path,
            "alpn": eff_alpn,
            "fp": eff_fp,
            "pbk": eff_pbk,
            "sid": eff_sid,
            "flow": eff_flow,
        }

    def _find_client_in_meta(
        self, meta: dict[str, Any], *, client_uuid: str = "", email: str = ""
    ) -> dict[str, Any] | None:
        raw_s = meta.get("settings") or "{}"
        try:
            ib_set = json.loads(raw_s) if isinstance(raw_s, str) else (raw_s if isinstance(raw_s, dict) else {})
        except ValueError:
            ib_set = {}
        u_low = (client_uuid or "").strip().lower()
        e_low = (email or "").strip().lower()
        for c in (ib_set.get("clients") or []):
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or c.get("uuid") or c.get("password") or "").strip().lower()
            cem = str(c.get("email") or "").strip().lower()
            if (u_low and cid == u_low) or (e_low and cem == e_low):
                return dict(c)
        return None

    def get_client_v3(self, email: str) -> dict[str, Any] | None:
        """Fetch a client via 3x-ui v3.x GET /panel/api/clients/get/{email}. Returns None if not found."""
        em = (email or "").strip()
        if not em:
            return None
        try:
            res = self._request("GET", f"/panel/api/clients/get/{quote(em, safe='')}")
            obj = res.get("obj") if isinstance(res, dict) else None
            return obj if isinstance(obj, dict) else None
        except XuiError:
            return None

    def get_client_links(self, email: str) -> list[str]:
        """Fetch exact panel-generated share URLs via 3x-ui v3.x GET /panel/api/clients/links/{email}."""
        em = (email or "").strip()
        if not em:
            return []
        try:
            res = self._request("GET", f"/panel/api/clients/links/{quote(em, safe='')}")
            obj = res.get("obj") if isinstance(res, dict) else None
            if isinstance(obj, list):
                return [str(x).strip() for x in obj if isinstance(x, str) and "://" in x]
        except XuiError:
            pass
        return []

    @staticmethod
    def _v3_record_to_update_payload(rec: dict[str, Any], *, protocol: str = "") -> dict[str, Any]:
        """Convert a v3 ClientRecord (from /clients/get/{email}) to a clean /clients/update/{email} payload."""
        raw_uuid = str(rec.get("uuid") or "").strip()
        raw_id = rec.get("id")
        eff_uuid = raw_uuid or (str(raw_id).strip() if isinstance(raw_id, str) and "-" in raw_id else "")

        payload: dict[str, Any] = {
            "email": str(rec.get("email") or ""),
            "enable": bool(rec.get("enable", True)),
            "totalGB": int(rec.get("totalGB") or 0),
            "expiryTime": int(rec.get("expiryTime") or 0),
            "limitIp": int(rec.get("limitIp") or 0),
            "limitHwid": int(rec.get("limitHwid") or 0),
            "subId": str(rec.get("subId") or ""),
            "comment": str(rec.get("comment") or ""),
            "security": str(rec.get("security") or ("auto" if protocol == "vmess" else "")),
            "flow": str(rec.get("flow") or ""),
            "reset": int(rec.get("reset") or 0),
            "resetDay": int(rec.get("resetDay") or 0),
            "resetMax": int(rec.get("resetMax") or 0),
            "resetWeekday": int(rec.get("resetWeekday") or 0),
        }
        tg_raw = rec.get("tgId")
        try:
            payload["tgId"] = int(tg_raw) if tg_raw not in (None, "") else 0
        except (TypeError, ValueError):
            payload["tgId"] = 0

        if eff_uuid:
            payload["uuid"] = eff_uuid
            payload["id"] = eff_uuid
        if rec.get("password"):
            payload["password"] = str(rec["password"])
        if rec.get("auth"):
            payload["auth"] = str(rec["auth"])
        if rec.get("secret"):
            payload["secret"] = str(rec["secret"])
        if rec.get("group"):
            payload["group"] = str(rec["group"])
        if rec.get("trafficReset"):
            payload["trafficReset"] = str(rec["trafficReset"])
        if rec.get("trafficResetDay") is not None:
            payload["trafficResetDay"] = int(rec.get("trafficResetDay") or 0)
        return payload

    def rebuild_client_uri(
        self,
        *,
        inbound_id: int,
        client_id: str,
        email: str,
        host: str,
        port: int = 443,
        protocol: str = "vmess",
        sni: str = "",
        remark: str = "",
    ) -> str:
        """Rebuild an up-to-date proxy URI using current Host/SNI & live inbound stream settings (or panel link)."""
        custom_host = (host or "").strip()
        if not custom_host and (email or "").strip():
            links = self.get_client_links(email)
            if links:
                return links[0]
        meta = self.get_inbound_meta(int(inbound_id)) if int(inbound_id) > 0 else {}
        sp = self._extract_stream_params(meta, protocol=protocol, port=port, sni=sni)
        return build_proxy_uri(
            protocol=sp["protocol"],
            client_id=client_id,
            email=email,
            host=custom_host or "vpn",
            port=sp["port"],
            network=sp["network"],
            security=sp["security"],
            sni=sp["sni"],
            ws_host=sp["ws_host"],
            path=sp["path"],
            alpn=sp["alpn"],
            fp=sp["fp"],
            pbk=sp["pbk"],
            sid=sp["sid"],
            flow=sp["flow"],
            remark=remark or email,
        )

    def add_client(
        self,
        *,
        inbound_id: int,
        email_tag: str = "",
        total_gb: float = 0,
        validity_days: int = 0,
        validity_hours: float = 0,
        protocol: str = "vless",
        host: str = "",
        port: int = 443,
        network: str = "",
        security: str = "",
        sni: str = "",
        path: str = "",
        alpn: str = "",
        fp: str = "",
        pbk: str = "",
        sid: str = "",
        client_uuid: str = "",
        exact_email: str = "",
        remark: str = "",
        tg_id: int = 0,
        limit_ip: int = 1,
        comment: str = "DukaBot",
    ) -> dict[str, Any]:
        """Provision a new 3x-ui client (v3.x /panel/api/clients/add native with exact UUID verification + v2 fallback)."""
        from app.product_types import generate_global_esim_uuid

        ib_id = int(inbound_id)
        if ib_id <= 0:
            raise XuiError("Invalid inbound_id")
        meta = self.get_inbound_meta(ib_id)
        if not meta:
            raise XuiError(f"Inbound ID #{ib_id} haikupatikana kwenye 3x-ui")

        sp = self._extract_stream_params(
            meta,
            protocol=protocol,
            port=port,
            network=network,
            security=security,
            sni=sni,
            path=path,
            alpn=alpn,
            fp=fp,
            pbk=pbk,
            sid=sid,
        )
        proto = sp["protocol"]
        forced_uuid = bool((client_uuid or "").strip())

        if forced_uuid:
            client_id = client_uuid.strip().lower()
        elif proto in ("vless", "vmess"):
            client_id = generate_global_esim_uuid()
        else:
            client_id = secrets.token_hex(12)

        if (exact_email or "").strip():
            client_email = (
                "".join(ch for ch in exact_email.strip() if ch.isalnum() or ch in ("-", "_", "."))[:48]
                or f"Global_eSIM_{secrets.token_hex(3)}"
            )
        else:
            safe_prefix = (
                "".join(ch for ch in (email_tag or "Global_eSIM") if ch.isalnum() or ch in ("-", "_"))[:32]
                or "Global_eSIM"
            )
            client_email = f"{safe_prefix}_{secrets.token_hex(2)}"

        gb_val = max(0.0, float(total_gb or 0))
        total_bytes = int(round(gb_val * (1024 ** 3))) if gb_val > 0 else 0
        hours_val = max(0.0, float(validity_hours or 0))
        days_val = max(0, int(validity_days or 0))
        if hours_val > 0:
            expiry_ms = int((time.time() + hours_val * 3600) * 1000)
        elif days_val > 0:
            expiry_ms = int((time.time() + days_val * 86400) * 1000)
        else:
            expiry_ms = 0
        eff_limit_ip = max(0, int(limit_ip))
        eff_tg_id = max(0, int(tg_id or 0))

        client_entry_v3: dict[str, Any] = {
            "email": client_email,
            "enable": True,
            "totalGB": total_bytes,
            "expiryTime": expiry_ms,
            "limitIp": eff_limit_ip,
            "limitHwid": 0,
            "tgId": eff_tg_id,
            "subId": secrets.token_hex(8),
            "comment": (comment or "DukaBot")[:64],
            "reset": 0,
        }
        if proto == "trojan":
            client_entry_v3["password"] = client_id
        elif proto == "vmess":
            client_entry_v3["uuid"] = client_id
            client_entry_v3["id"] = client_id
            client_entry_v3["security"] = "auto"
        else:
            client_entry_v3["uuid"] = client_id
            client_entry_v3["id"] = client_id
            if sp["flow"]:
                client_entry_v3["flow"] = sp["flow"]

        used_v3 = False
        try:
            self._request(
                "POST",
                "/panel/api/clients/add",
                payload={"client": client_entry_v3, "inboundIds": [ib_id]},
            )
            used_v3 = True
        except XuiError as exc:
            if not self._is_404(exc):
                raise
            # Automatic fallback for legacy 3x-ui v2 panels
            client_entry_v2 = dict(client_entry_v3)
            client_entry_v2.pop("uuid", None)
            client_entry_v2.pop("limitHwid", None)
            client_entry_v2.pop("comment", None)
            client_entry_v2["tgId"] = str(eff_tg_id) if eff_tg_id > 0 else ""
            if proto in ("vless", "vmess"):
                client_entry_v2["id"] = client_id
            if proto == "vless":
                client_entry_v2["flow"] = sp["flow"]
            self._request(
                "POST",
                "/panel/api/inbounds/addClient",
                payload={"id": ib_id, "settings": json.dumps({"clients": [client_entry_v2]}, separators=(",", ":"))},
            )

        # Read back actual stored UUID on v3.x so delivered link NEVER mismatches Xray
        if used_v3 and proto in ("vless", "vmess"):
            v3_chk = self.get_client_v3(client_email)
            rec_chk = v3_chk.get("client") if isinstance(v3_chk, dict) else None
            if isinstance(rec_chk, dict):
                raw_u = str(rec_chk.get("uuid") or "").strip()
                if not raw_u and isinstance(rec_chk.get("id"), str) and "-" in rec_chk["id"]:
                    raw_u = rec_chk["id"].strip()
                if raw_u and raw_u.lower() != client_id.lower():
                    if forced_uuid:
                        raise XuiError(
                            f"3x-ui UUID mismatch for locked file (expected {client_id}, stored {raw_u})"
                        )
                    logger.warning(
                        "3x-ui stored UUID %s instead of %s for %s — syncing delivered URI",
                        raw_u,
                        client_id,
                        client_email,
                    )
                    client_id = raw_u

        # Prefer exact panel-generated URI on v3 when no custom Host/SNI override was supplied
        uri = ""
        if used_v3 and not (host or "").strip():
            links = self.get_client_links(client_email)
            if links:
                uri = links[0]
        if not uri:
            uri = build_proxy_uri(
                protocol=proto,
                client_id=client_id,
                email=client_email,
                host=host or "vpn",
                port=sp["port"],
                network=sp["network"],
                security=sp["security"],
                sni=sp["sni"],
                ws_host=sp["ws_host"],
                path=sp["path"],
                alpn=sp["alpn"],
                fp=sp["fp"],
                pbk=sp["pbk"],
                sid=sp["sid"],
                flow=sp["flow"],
                remark=remark or client_email,
            )
        return {
            "email": client_email,
            "client_id": client_id,
            "protocol": proto,
            "uri": uri,
            "expiry_ms": expiry_ms,
            "total_bytes": total_bytes,
        }

    def renew_client(
        self,
        *,
        inbound_id: int,
        client_uuid: str,
        email: str,
        total_gb: float,
        validity_days: int,
        protocol: str = "vmess",
    ) -> dict[str, Any]:
        """Renew an existing 3x-ui client (same UUID & file): extend expiry, refresh GB quota & reset traffic."""
        ib_id = int(inbound_id)
        cid = (client_uuid or "").strip().lower()
        em = (email or "").strip()
        if ib_id <= 0 or (not cid and not em):
            raise XuiError("Missing inbound_id or client identifier for renewal")

        gb_val = max(0.0, float(total_gb or 0))
        total_bytes = int(round(gb_val * (1024 ** 3))) if gb_val > 0 else 0
        days_val = max(0, int(validity_days or 0))
        now_ms = int(time.time() * 1000)

        # ---- 1) Try 3x-ui v3.x native path first ----
        v3_obj = self.get_client_v3(em) if em else None
        if v3_obj and isinstance(v3_obj.get("client"), dict):
            rec = v3_obj["client"]
            cur_exp_ms = int(rec.get("expiryTime") or 0)
            if days_val > 0:
                base_ms = cur_exp_ms if cur_exp_ms > now_ms else now_ms
                new_exp_ms = base_ms + (days_val * 86400 * 1000)
            else:
                new_exp_ms = 0

            upd = self._v3_record_to_update_payload(rec, protocol=protocol)
            upd["enable"] = True
            upd["limitIp"] = max(1, int(upd.get("limitIp") or 1))
            upd["totalGB"] = total_bytes
            upd["expiryTime"] = new_exp_ms
            eff_email = str(upd.get("email") or em)
            eff_key = str(upd.get("uuid") or upd.get("id") or upd.get("password") or cid)

            self._request("POST", f"/panel/api/clients/update/{quote(eff_email, safe='')}", payload=upd)
            attached_ids = [int(x) for x in (v3_obj.get("inboundIds") or []) if str(x).isdigit()]
            if ib_id not in attached_ids:
                try:
                    self._request(
                        "POST",
                        f"/panel/api/clients/{quote(eff_email, safe='')}/attach",
                        payload={"inboundIds": [ib_id]},
                    )
                except XuiError as exc:
                    logger.warning("v3 attach inbound %s skipped for %s: %s", ib_id, eff_email, exc)
            try:
                self._request("POST", f"/panel/api/clients/resetTraffic/{quote(eff_email, safe='')}")
            except XuiError as exc:
                logger.warning("v3 resetTraffic skipped for %s: %s", eff_email, exc)
            return {
                "email": eff_email,
                "client_id": eff_key,
                "expiry_ms": new_exp_ms,
                "total_bytes": total_bytes,
            }

        # ---- 2) Fallback: check inbound metadata (v2 or UUID lookup) ----
        meta = self.get_inbound_meta(ib_id)
        if not meta:
            raise XuiError(f"Inbound ID #{ib_id} haikupatikana kwenye 3x-ui")
        existing = self._find_client_in_meta(meta, client_uuid=cid, email=em)

        if existing is None:
            return self.add_client(
                inbound_id=ib_id,
                email_tag=em or f"Global_eSIM_{secrets.token_hex(3)}",
                exact_email=em or f"Global_eSIM_{secrets.token_hex(3)}",
                client_uuid=cid,
                total_gb=gb_val,
                validity_days=days_val,
                protocol=protocol,
            )

        # If we found client by UUID in meta and its email exists on v3, renew via v3
        meta_email = str(existing.get("email") or em)
        if meta_email and meta_email != em:
            v3_by_meta = self.get_client_v3(meta_email)
            if v3_by_meta and isinstance(v3_by_meta.get("client"), dict):
                return self.renew_client(
                    inbound_id=ib_id,
                    client_uuid=cid,
                    email=meta_email,
                    total_gb=total_gb,
                    validity_days=validity_days,
                    protocol=protocol,
                )

        cur_exp_ms = int(existing.get("expiryTime") or 0)
        if days_val > 0:
            base_ms = cur_exp_ms if cur_exp_ms > now_ms else now_ms
            new_exp_ms = base_ms + (days_val * 86400 * 1000)
        else:
            new_exp_ms = 0

        existing["enable"] = True
        existing["limitIp"] = 1
        existing["totalGB"] = total_bytes
        existing["expiryTime"] = new_exp_ms
        eff_email = meta_email
        eff_key = str(existing.get("id") or existing.get("password") or cid)

        self._request(
            "POST",
            f"/panel/api/inbounds/updateClient/{quote(eff_key, safe='')}",
            payload={"id": ib_id, "settings": json.dumps({"clients": [existing]}, separators=(",", ":"))},
        )
        if eff_email:
            try:
                self._request("POST", f"/panel/api/inbounds/{ib_id}/resetClientTraffic/{quote(eff_email, safe='')}")
            except XuiError as exc:
                logger.warning("resetClientTraffic skipped for %s: %s", eff_email, exc)

        return {
            "email": eff_email,
            "client_id": eff_key,
            "expiry_ms": new_exp_ms,
            "total_bytes": total_bytes,
        }

    def set_client_enabled(self, *, inbound_id: int, client_uuid: str, email: str, enable: bool) -> bool:
        em = (email or "").strip()
        if em:
            ep = "/panel/api/clients/bulkEnable" if enable else "/panel/api/clients/bulkDisable"
            try:
                self._request("POST", ep, payload={"emails": [em]})
                return True
            except XuiError as exc:
                if not self._is_404(exc):
                    raise

        ib_id = int(inbound_id)
        meta = self.get_inbound_meta(ib_id)
        if not meta:
            raise XuiError(f"Inbound ID #{ib_id} haikupatikana")
        existing = self._find_client_in_meta(meta, client_uuid=client_uuid, email=em)
        if not existing:
            raise XuiError("Client haikupatikana kwenye 3x-ui")
        existing["enable"] = bool(enable)
        eff_key = str(existing.get("id") or existing.get("password") or client_uuid)
        self._request(
            "POST",
            f"/panel/api/inbounds/updateClient/{quote(eff_key, safe='')}",
            payload={"id": ib_id, "settings": json.dumps({"clients": [existing]}, separators=(",", ":"))},
        )
        return True

    def reset_client_traffic(self, *, inbound_id: int, email: str) -> bool:
        ib_id = int(inbound_id)
        em = (email or "").strip()
        if not em:
            raise XuiError("Missing email for traffic reset")
        try:
            self._request("POST", f"/panel/api/clients/resetTraffic/{quote(em, safe='')}")
            return True
        except XuiError as exc:
            if not self._is_404(exc):
                raise
        if ib_id <= 0:
            raise XuiError("Missing inbound_id for legacy v2 traffic reset")
        self._request("POST", f"/panel/api/inbounds/{ib_id}/resetClientTraffic/{quote(em, safe='')}")
        return True

    def delete_client(
        self,
        email: str,
        *,
        inbound_id: int = 0,
        client_uuid: str = "",
        keep_traffic: bool = False,
    ) -> bool:
        """Delete a client via 3x-ui v3.x POST /panel/api/clients/del/{email} (with legacy v2 fallback)."""
        em = (email or "").strip()
        ib_id = int(inbound_id or 0)
        cid = (client_uuid or "").strip()
        if not em and not (ib_id > 0 and cid):
            return False
        kt = 1 if keep_traffic else 0
        if em:
            try:
                self._request("POST", f"/panel/api/clients/del/{quote(em, safe='')}?keepTraffic={kt}")
                return True
            except XuiError as exc:
                if not self._is_404(exc):
                    raise
        if ib_id > 0 and cid:
            self._request("POST", f"/panel/api/inbounds/{ib_id}/delClient/{quote(cid, safe='')}")
            return True
        raise XuiError("Cannot delete client on legacy panel without inbound_id and client_uuid")

    def get_client_usage(self, email: str) -> dict[str, Any] | None:
        em = (email or "").strip()
        if not em:
            return None
        ep_mode = getattr(self, "_traffic_ep_mode", None)
        q_em = quote(em, safe="")
        if ep_mode == "legacy":
            data = self._request("GET", f"/panel/api/inbounds/getClientTrafficsByEmail/{q_em}")
        elif ep_mode == "v3":
            data = self._request("GET", f"/panel/api/clients/traffic/{q_em}")
        else:
            try:
                data = self._request("GET", f"/panel/api/clients/traffic/{q_em}")
                self._traffic_ep_mode = "v3"
            except XuiError as exc:
                if not self._is_404(exc):
                    raise
                data = self._request("GET", f"/panel/api/inbounds/getClientTrafficsByEmail/{q_em}")
                self._traffic_ep_mode = "legacy"
        obj = data.get("obj") if isinstance(data, dict) else None
        if not isinstance(obj, dict):
            return None
        up = int(obj.get("up") or 0)
        down = int(obj.get("down") or 0)
        used = up + down
        total = int(obj.get("total") or 0)
        rem = max(0, total - used) if total > 0 else None
        exp_ms = int(obj.get("expiryTime") or 0)
        return {
            "email": str(obj.get("email") or em),
            "enable": bool(obj.get("enable", True)),
            "up_bytes": up,
            "down_bytes": down,
            "used_bytes": used,
            "total_bytes": total,
            "rem_bytes": rem,
            "expiry_ts": (exp_ms // 1000) if exp_ms > 0 else None,
        }

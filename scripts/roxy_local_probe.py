"""
Roxy 本地 API（roxy-unlimited-windows）探测脚本

用途：在 GitHub Actions 的 Windows runner 上验证
  1) RoxyBrowser 4.0.5 + RoxyChrome 152 可启动
  2) 本地 API(50001) 能建档案 / 开窗口 / 关闭 / 删除
  3) 挂接 Selenium 后，页面内 fetch 能走通 muse.ai 协议（open_home / restart）

用法：
  python scripts/roxy_local_probe.py [--proxy URL] [--keep]
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from musepy.client import MuseClient
from musepy.roxy_client import RoxyBrowserClient
from musepy.roxy_session import RoxySession


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default=os.environ.get("ROXY_API_BASE", "http://127.0.0.1:50001"))
    ap.add_argument("--proxy", default=os.environ.get("PROBE_PROXY", ""))
    ap.add_argument("--headless", action="store_true", default=True)
    ap.add_argument("--keep", action="store_true", help="保留档案不删除")
    args = ap.parse_args()

    cfg = {
        "roxy_mode": "local",
        "roxy_api_base": args.api,
        "roxy_keep_profile": bool(args.keep),
        "roxy_open_headless": True,
        "roxy_locale": "en-US",
    }
    client = RoxyBrowserClient.from_config(cfg)
    session = RoxySession(client, keep_profile=bool(args.keep))
    try:
        pid = session.create(
            name="muse-probe",
            os_name="Windows 11",
            proxy_url=args.proxy or "direct",
        )
        print(f"[probe] created dirId={pid}", flush=True)
        opened = session.open(headless=True)
        print(f"[probe] open raw={json.dumps(opened.raw, ensure_ascii=False)[:600]}", flush=True)
        transport = session.attach()
        c = MuseClient(lang="en", session=transport)
        r_home = c.open_home()
        print(f"[probe] open_home status={r_home.status_code} len={len(r_home.text)}", flush=True)
        csrf = c.restart()
        print(f"[probe] restart ok csrf_len={len(csrf or '')}", flush=True)
        cookies = {x.name: x.value for x in c.s.cookies.jar}
        print(f"[probe] cookie names={sorted(cookies)}", flush=True)
        print(f"[probe] csrf_cookie={cookies.get('hatch_native_auth_csrf', '')[:60]!r} "
              f"csrf_tok={csrf[:60]!r}", flush=True)
        try:
            from musepy import caa
            f = caa.Caa(c.fp, c.lang, waterfall_id=c.waterfall_id)
            f.page_shown(c.s)
            time.sleep(2)
            f.focus(c.s)
            time.sleep(0.5)
            f.continue_clicked(c.s)
            f.registration_start(c.s)
            print("[probe] caa funnel sent", flush=True)
        except Exception as e:
            print(f"[probe] caa exception: {e}", flush=True)
        print("[probe] sleeping 3s, then checking cookie token again ...", flush=True)
        time.sleep(3)
        c.s.cookies.refresh()
        cookies2 = {x.name: x.value for x in c.s.cookies.jar}
        print(f"[probe] csrf_cookie_after={cookies2.get('hatch_native_auth_csrf', '')[:60]!r} "
              f"same={cookies2.get('hatch_native_auth_csrf') == cookies.get('hatch_native_auth_csrf')}", flush=True)
        probe_email = f"probe{int(time.time())}@66u.dwarfmail.net"
        try:
            r_otp = c.s.post(
                "https://muse.ai/api/auth/native/send-otp",
                headers=c._auth_headers(),
                data=json.dumps({"contact_point": probe_email}),
            )
            print(f"[probe] send-otp status={r_otp.status_code} body={r_otp.text[:200]}", flush=True)
        except Exception as e:
            print(f"[probe] send-otp exception: {e}", flush=True)
        snap = session.snapshot()
        print(f"[probe] snapshot cookies={len(snap.get('cookies') or [])} url={snap.get('url')}", flush=True)
        tz = session.driver.execute_script(
            "return {tz: Intl.DateTimeFormat().resolvedOptions().timeZone, "
            "lang: navigator.language, ua: navigator.userAgent};"
        )
        print(f"[probe] env={json.dumps(tz, ensure_ascii=False)}", flush=True)
        print("[probe] RESULT: OK", flush=True)
    finally:
        try:
            session.close()
        except Exception:
            pass
        if not args.keep and session.profile_id:
            try:
                session.purge_profile()
            except Exception as e:
                print(f"[probe] purge failed: {e}", flush=True)


if __name__ == "__main__":
    main()

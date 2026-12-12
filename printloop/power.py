"""Printer power through a smart plug, so the K1C is only on when it's needed.

The K1C's mainboard and power-supply fans are wired straight to power and run whenever it's on; Klipper
can't turn them off. So `printloop serve` switches a smart plug instead:

- on: when a job reaches the printer (before preflight), or when someone posts `power on`;
- off: after POWER_OFF_IDLE_MINUTES with no job, nothing printing or paused, no heater targets and the
  nozzle below POWER_OFF_MAX_NOZZLE_C (cutting power to a hot nozzle stops the hotend fan: heat creep).
  The same rules apply to `power off` from an approver and `printloop power off`.

Prints started from the touchscreen or Creality Print need the plug switched on first (`power on`, the
plug's button or its app); once they finish and cool down, the idle timer switches it off again.

Supported: Shelly plugs on the local network (PRINTER_POWER=shelly, SHELLY_URL=http://<plug ip>), Gen2+
(Plus/Pro, RPC API) and Gen1 (/relay/0). If the plug has a password, set SHELLY_PASSWORD (Gen2 uses the
user `admin`). In the plug's own settings, set "power on default" to "off" or "restore last state",
never "on" (so a power cut doesn't leave the printer on).
"""
from __future__ import annotations

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

from .config import Config


class Plug:
    """No smart plug configured: the printer stays as it is."""
    enabled = False
    name = "none"

    def is_on(self) -> bool | None:
        return None

    def on(self) -> None:
        raise RuntimeError("No smart plug is set up (PRINTER_POWER)")

    def off(self) -> None:
        raise RuntimeError("No smart plug is set up (PRINTER_POWER)")


class ShellyPlug(Plug):
    enabled = True
    name = "shelly"

    def __init__(self, url: str, password: str | None = None, timeout: float = 5.0):
        self.url, self.password, self.timeout = url.rstrip("/"), password, timeout
        self.gen1: bool | None = None  # detected on first use

    def _get(self, path: str, params: dict | None = None, gen1: bool = False) -> requests.Response:
        auth = None
        if self.password:
            auth = HTTPBasicAuth("admin", self.password) if gen1 else HTTPDigestAuth("admin", self.password)
        return requests.get(self.url + path, params=params, auth=auth, timeout=self.timeout)

    def _detect(self) -> bool:
        if self.gen1 is None:
            r = self._get("/rpc/Switch.GetStatus", {"id": 0})
            self.gen1 = r.status_code == 404
            if not self.gen1:
                r.raise_for_status()
        return self.gen1

    def is_on(self) -> bool:
        if self._detect():
            r = self._get("/relay/0", gen1=True)
            r.raise_for_status()
            return bool(r.json()["ison"])
        r = self._get("/rpc/Switch.GetStatus", {"id": 0})
        r.raise_for_status()
        return bool(r.json()["output"])

    def _set(self, on: bool) -> None:
        if self._detect():
            r = self._get("/relay/0", {"turn": "on" if on else "off"}, gen1=True)
        else:
            r = self._get("/rpc/Switch.Set", {"id": 0, "on": "true" if on else "false"})
        r.raise_for_status()

    def on(self) -> None:
        self._set(True)

    def off(self) -> None:
        self._set(False)


def from_config(cfg: Config) -> Plug:
    if cfg.printer_power == "shelly":
        if not cfg.shelly_url:
            raise SystemExit("PRINTER_POWER=shelly needs SHELLY_URL=http://<plug ip>")
        return ShellyPlug(cfg.shelly_url, cfg.shelly_password)
    if cfg.printer_power not in ("", "none"):
        raise SystemExit(f"Unknown PRINTER_POWER={cfg.printer_power!r} (use shelly or none)")
    return Plug()


def why_not_off(printer, max_nozzle_c: float) -> str | None:
    """Why cutting power now would be wrong, or None if it's safe. Unreachable counts as unsafe: we can't
    see what it's doing (it may also still be booting)."""
    try:
        if busy := printer.busy_reason():
            return f"the printer is busy ({busy})"
        nozzle = printer.nozzle_temp()
    except Exception as e:
        return f"can't check the printer ({str(e)[:80]})"
    if nozzle is None:
        return "can't read the nozzle temperature"
    if nozzle >= max_nozzle_c:
        return f"the nozzle is still {nozzle:.0f}°C (waiting for it to cool below {max_nozzle_c:.0f}°C)"
    return None

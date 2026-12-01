"""Simulated Keysight B2900 SMU reading a Faraday cup.

Subclasses the service's SCPI driver and replaces only the socket layer, so the
service's ranging, NPLC and telemetry code runs for real. The beam current is a
small mass spectrum: it listens to the magnet and PLC telemetry and puts
Gaussian peaks where the HMI mass-scan calibration (k = 1391.9, offset 0.223 A)
expects them, so a mass scan in the simulator finds O, Si-28/29/30 and friends.
The peaks scale with the source's extracted beam (the extraction current above its
50 MOhm bleed), so nothing arrives until the source is running (see src/sim/plc.py).
The cup is behind the sample: it reads nothing while the stage is in, as the stage meter's
telemetry says (the spot plan's steps, src/sim/stage_meter.py), half at the sample's edge.

Injected faults (SINDIE_SIM_FAULTS): smu_disconnect.
"""
import atexit
import math
import random
import threading
import time

import orjson
import zmq

from src.sim import injected_faults

K_FACTOR = 1391.9
I_OFFSET = 0.223
PEAK_SIGMA_A = 0.06
# amu -> peak height in amps at REFERENCE_EXTRACTED_UA of extracted beam
# (negative-ion sputter source on a silicon target, roughly)
SPECIES = {12: 4e-9, 16: 30e-9, 17: 8e-9, 24: 3e-9, 28: 120e-9, 29: 6.5e-9, 30: 4.5e-9, 56: 2e-9}
REFERENCE_EXTRACTED_UA = 20.0
BLEED_MA_PER_KV = 1.0 / 50.0


class _BeamModel:
    """Background subscriber holding the latest magnet current and beam energy. Stopped at exit:
    a thread left inside a ZeroMQ poll while the interpreter shuts down can crash it (the test
    run then ended with a segfault after every test had passed)."""

    def __init__(self):
        from src.core.network_map import ZMQ_PORT_MAGNET_PUB, ZMQ_PORT_PLC_PUB, ZMQ_PORT_STAGE_METER_PUB
        self.mag_a = 0.0
        self.stage = "retracted"        # where the stage is, from the stage meter's telemetry
        self.energy_kev = 0.0
        self.extracted_ua = 0.0
        self.fc_inserted = None         # the Faraday cup's flags, from the PLC (None until known)
        self.fc_retracted = None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, args=(ZMQ_PORT_MAGNET_PUB, ZMQ_PORT_PLC_PUB,
                                                            ZMQ_PORT_STAGE_METER_PUB), name="sim-beam", daemon=True)
        self._t.start()
        atexit.register(self.close)

    def close(self):
        self._stop.set()
        self._t.join(timeout=2.0)

    def _run(self, mag_ep, plc_ep, stage_ep):
        ctx = zmq.Context()
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.SUBSCRIBE, b"")
        sub.connect(mag_ep)
        sub.connect(plc_ep)
        sub.connect(stage_ep)
        try:
            while not self._stop.is_set():
                if not sub.poll(200):
                    continue
                try:
                    d = orjson.loads(sub.recv_multipart()[1])
                except (ValueError, IndexError):
                    continue
                if "ion_beam.beamline.magnet.rb_current" in d:
                    self.mag_a = d["ion_beam.beamline.magnet.rb_current"] or 0.0
                if "ion_beam.endstation.dose_plan.stage" in d:
                    self.stage = d.get("ion_beam.endstation.dose_plan.stage") or "retracted"
                if "ion_beam.beamline.diagnostics.stat_fc_retracted" in d:
                    self.fc_inserted = d.get("ion_beam.beamline.diagnostics.stat_fc_inserted")
                    self.fc_retracted = d.get("ion_beam.beamline.diagnostics.stat_fc_retracted")
                if "ion_beam.source.extraction.rb_voltage" in d:
                    ext = d.get("ion_beam.source.extraction.rb_voltage") or 0.0
                    tgt = d.get("ion_beam.source.target.rb_voltage") or 0.0
                    self.energy_kev = ext + tgt
                    ext_ma = d.get("ion_beam.source.extraction.rb_current") or 0.0
                    self.extracted_ua = max(0.0, (ext_ma - ext * BLEED_MA_PER_KV) * 1000.0)
        finally:
            sub.close(0)
            ctx.term()

    def cup_out(self) -> bool:
        """The Faraday cup out of the beam path."""
        return bool(self.fc_retracted) and not self.fc_inserted

    def stage_in(self) -> bool:
        """The stage in the beam (the stage meter says so)."""
        return self.stage in ("inserted", "moving")

    def cup_current(self):
        """What reaches the cup, behind the sample: nothing while the stage is in, half at its edge."""
        return self.beam_current() * (0.0 if self.stage_in() else 0.5 if self.stage == "edge" else 1.0)

    def beam_current(self):
        e_ev = self.energy_kev * 1000.0
        if e_ev < 1000.0:   # no extraction -> no beam
            return 0.0
        scale = self.extracted_ua / REFERENCE_EXTRACTED_UA
        total = 0.0
        for amu, height in SPECIES.items():
            centre = math.sqrt(amu * e_ev / K_FACTOR) - I_OFFSET
            total += scale * height * math.exp(-((self.mag_a - centre) ** 2) / (2 * PEAK_SIGMA_A ** 2))
        return total


_BEAM = None


def beam():
    global _BEAM
    if _BEAM is None:
        _BEAM = _BeamModel()
    return _BEAM


class _NullSock:
    def settimeout(self, t):
        pass

    def close(self):
        pass


def make_fake_smu(base_class):
    """Build the fake as a subclass of the service's own SmuScpiProtocol."""

    class FakeSmuProtocol(base_class):
        def __init__(self, ip, port=5025):
            super().__init__(ip, port)
            self._volt = 0.0
            self._range = 10e-9
            self._nplc = 1.0
            beam()

        def connect(self):
            if "smu_disconnect" in injected_faults():
                self.connected = False
                return False
            self.sock = _NullSock()
            self.connected = True
            self._volt = 0.0   # the real connect() sends *RST: source back to 0 V
            self.set_nplc(self.current_nplc)
            self.timeout_counter = 0
            return True

        def send_cmd(self, cmd):
            if not self.connected:
                return
            c = cmd.upper()
            try:
                if c.startswith(":SOUR:VOLT ") and "PROT" not in c and "MODE" not in c:
                    self._volt = float(cmd.split()[-1])
                elif c.startswith(":SENS:CURR:RANG ") and "AUTO" not in c:
                    self._range = float(cmd.split()[-1])
                elif c.startswith(":SENS:CURR:NPLC "):
                    self._nplc = float(cmd.split()[-1])
            except ValueError:
                pass

        def query(self, cmd):
            if not self.connected:
                return None
            if "smu_disconnect" in injected_faults():
                self.connected = False
                return None
            if "MEAS" in cmd.upper():
                time.sleep(min(0.5, 2 * self._nplc / 50.0))
                i = beam().cup_current() + random.gauss(0.0, 2e-11) + self._volt * 1e-12
                if abs(i) > 1.05 * self._range:
                    i = 9.91e37
                v = self._volt if self.output_state else 0.0
                return f"{v:+.6E};{i:+.6E}"
            if cmd.strip() == "*OPC?":
                return "1"
            return "0"

    return FakeSmuProtocol

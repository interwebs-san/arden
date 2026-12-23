# © 2026 Zachary Scott Nelson (O.G. Interwebs) / ANTE — MIT License.
"""Local .hum guard: hash-chained audit + fail-closed approval for ANTE systems.
Workspace-only integration shim; manifests are data, writes need owner approval."""
import hashlib, json, time
class Denied(Exception): pass
class HumGuard:
    def __init__(self, system, approver=None):
        self.system=system; self.approver=approver; self.ledger=[]; self.prev="0"*64
    def _log(self, register, action, payload, outcome):
        e={"ts":time.time(),"system":self.system,"register":register,"action":action,
           "payload_hash":hashlib.sha256(json.dumps(payload,sort_keys=True,default=str).encode()).hexdigest(),
           "outcome":outcome,"prev":self.prev}
        e["hash"]=hashlib.sha256(json.dumps(e,sort_keys=True).encode()).hexdigest()
        self.prev=e["hash"]; self.ledger.append(e); return e
    def kun(self, action, fn, payload=None):  # read, audited, no mutation gate
        r=fn(); self._log(".kun",action,payload or {},"ok"); return r
    def san(self, action, fn, payload=None):  # write, owner-approved fail-closed
        if not self.approver or not self.approver(action,payload):
            self._log(".san",action,payload or {},"denied"); raise Denied(action)
        r=fn(); self._log(".san",action,payload or {},"approved-ok"); return r
    def verify(self):
        prev="0"*64
        for e in self.ledger:
            if e["prev"]!=prev: return False
            h=e.pop("hash"); ok=hashlib.sha256(json.dumps(e,sort_keys=True).encode()).hexdigest()==h; e["hash"]=h
            if not ok: return False
            prev=h
        return True

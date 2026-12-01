import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from case_domain_reader import (CaseDomainReader, resolve_domain,  # noqa: E402
                                resolve_subcategory, FALLBACK_DOMAIN)

JSON = sys.argv[1]
data = json.loads(Path(JSON).read_text(encoding="utf-8"))
doms = data["domains"]

captured = {}


def stub_llm(reply):
    def llm(prompt, system):
        captured["prompt"] = prompt
        return reply
    return llm


# 1. Connectivity / Roaming case; model answers with a sloppy domain string
r = CaseDomainReader(JSON, stub_llm(
    'Sure! {"clean_description":"DUT drops when roaming between APs",'
    '"reasoning":"roam","issue_domain":"connectivity issue","issue_subcategory":"roam"}'))
res = r.classify(subject="Roaming failure on AX211",
                 description="DUT roams from AP1 to AP2 and drops.",
                 env_detail={"Steps to reproduce": "walk between APs", "Frequency": ""},
                 comments=[("2026-10-02 10:00", "Partner", "Logs attached"),
                           ("2026-10-01 09:00", "Agent", "Please share WRT logs")],
                 attachments=[("wrt_logs.zip", "2026-10-02", "WRT capture")])
assert res["issue_domain"] == "Connectivity", res
assert res["issue_subcategory"] == "Roaming", res
p = captured["prompt"]
for d in doms:
    assert f"- {d}" in p, d
assert "#1 (2026-10-01 09:00) [Agent]: Please share WRT logs" in p
assert "#2 (2026-10-02 10:00) [Partner]: Logs attached" in p
assert "Steps to reproduce: walk between APs" in p and "Frequency:" not in p
assert "- wrt_logs.zip | uploaded: 2026-10-02 | note: WRT capture" in p
print("case 1 OK ->", res["issue_domain"], "/", res["issue_subcategory"])

# 2. nonsense domain -> Others
r2 = CaseDomainReader(JSON, stub_llm('{"issue_domain":"Quantum entanglement","issue_subcategory":""}'))
res2 = r2.classify(subject="weird", description="weird thing")
assert res2["issue_domain"] == FALLBACK_DOMAIN and res2["issue_subcategory"] == "", res2
print("case 2 OK ->", res2["issue_domain"])

# 3. alias + acronym sub-category + unparseable reply
assert resolve_domain("Yellow Bang (YB)", doms) == "Yellow Bang"
assert resolve_domain("wake on wlan", doms) == "WowLAN"
assert resolve_domain("P2P", doms) == "P2P (Miracast)"
assert resolve_domain("", doms) == FALLBACK_DOMAIN
assert resolve_subcategory("OEM Tools", "", doms, "constant antenna noise in DRTU run") == "DRTU"
assert resolve_subcategory("Connectivity", "", doms, "cannot connect to AP") == "Connectivity"
r3 = CaseDomainReader(JSON, stub_llm("I cannot help with that."))
res3 = r3.classify(subject="x", description="y")
assert res3["issue_domain"] == FALLBACK_DOMAIN and "error" in res3
print("case 3 OK (aliases, acronyms, unparseable reply)")
print("prompt chars:", len(p))

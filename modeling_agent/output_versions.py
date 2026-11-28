"""Fingerprints and provenance shared by the question outputs."""
from hashlib import sha256
import json

from . import question_results


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode()).hexdigest()


def figure_inputs(packet, ledger):
    outputs = []
    figures = [{**row, "question": packet["question"], "packet_id": packet["id"]}
               for row in packet["delivery"]["figures"]]
    for figure in figures + packet["reused_figures"]:
        result = next(row for row in ledger[figure["question"]]["rows"] if row["id"] == figure["result_id"])
        evidence = result["evidence"]
        outputs.append({**figure, "source_status": result["status"],
                        "source_evidence_id": evidence["id"] if result["status"] == "verified" else ""})
    return outputs


def snapshots(p, state, ledger):
    # Restoring an export creates a new local project ID. Its content should still compare equal.
    from .questions import brief_rows

    shared_inputs = digest({
        "notes": p["notes"], "contracts": p.get("contracts", []),
        "sources": [{key: row[key] for key in ("id", "name", "sha256", "pages")} for row in p["sources"]],
    })
    snapshots = {}
    for question in brief_rows(p):
        q = question["id"]
        item = state[q]
        packet = item["packet"]
        if not packet:
            continue
        figures = figure_inputs(packet, ledger)
        results = []
        for row in ledger[q]["rows"]:
            evidence = row["evidence"]
            results.append({
                "id": row["id"], "status": row["status"],
                "evidence_id": evidence["id"] if evidence else "",
                "file": evidence["file"] if evidence else None,
                "review": question_results.review_of(evidence),
                **{key: row[key] for key in ("audit", "related_audits") if key in row},
            })
        content = {
            "schema": 1, "input_digest": shared_inputs, "question": question,
            "decision": item["decision"], "packet": packet, "results": results,
            "upstream_results": ledger[q]["upstream"], "figure_inputs": figures,
        }
        snapshots[q] = {"fingerprint": digest(content), "figures": figures}
    return snapshots

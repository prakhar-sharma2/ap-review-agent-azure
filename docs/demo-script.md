# Demo video script (about 12 minutes)

The assessment asks the video to explain the architecture and approach, and to demonstrate **a PDF and a standalone image end to
end**, showing key decisions, annotated evidence, exceptions, and **one issue with its fix**.

## Before recording (about 10 minutes)

```powershell
cd C:\Users\PrakharSharma\Documents\APReviewAgent; .\.venv\Scripts\Activate.ps1; az login
python -m scripts.check_access                       # everything OK
python -m scripts.demo_source_update --revert         # only if the last demo left PO-5005 at revision 2
python -c "from ap_agent import store; store.reset()" # clean review cases for the C7 / approval demo
python -m scripts.annotate INV-1001 INV-1002 DN-7004 GRN-7001 GRN-7007
python -m evals.report
```

Open these tabs:
- **VS Code:** README.md (Markdown preview, architecture diagram), evals/REPORT.md, `runs/annotated/*.png`,
  `data/samples/S04_delivery_photo_conflict/DN-7004.jpg`, `ap_agent/reconcile.py`.
- **Azure portal:** resource group `rg-apreview-poc`; the AI Search index `ap-evidence` (Search explorer); the Foundry project →
  Evaluations (latest run).
- **Terminal:** font size up; clear between segments.

To show a **live** Content Understanding call for one file instead of a cached one, delete that file's cache entries first:
```powershell
$h=(Get-FileHash data\samples\S04_delivery_photo_conflict\DN-7004.jpg -Algorithm SHA256).Hash.ToLower().Substring(0,16)
Remove-Item runs\cu_cache\*_$h.json
```

---

## 1. Intro (0:00–0:45)
**Say:** "This is an accounts-payable review agent on Azure. It reconciles invoices, purchase orders, goods receipts and standalone
photos, and returns ready_for_approval, needs_review or reject with cited evidence. It uses Foundry models and the Responses API,
Content Understanding including agentic mode, and Azure AI Search. The guiding principle: models supply evidence, code decides,
humans approve."

## 2. Architecture and approach (0:45–2:45)
**Show:** the README architecture diagram, then the portal resource group.
- **Ingestion:**
  - One CU router call per file classifies, splits and routes it to typed analyzers that return grounded fields with confidence and
    regions.
  - Photos also get gpt-4.1-mini vision. Every document gets a safety scan.
  - Bundled packets escalate to CU agentic mode.
  - The output is versioned JSON in Blob.
- **Search:** the indexer and skillset only embed and project chunks. "Extraction happens once, at ingestion, so there's no duplicate
  OCR. Chunks keep the page, bounding box and OCR line IDs for citations."
- **Review:** the user talks to the service. It injects identity and a deadline. The model chooses tools; tools run locally under
  guards; the deterministic reconciler is the only source of the decision; writes need human confirmation; there is no payment tool.
- **Keyless everywhere:** managed identities and RBAC, shared keys disabled, pinned model versions, $30 budget alert.
- **Real-world constraint:** "prebuilt-invoice needs gpt-4.1 or gpt-5.x and this subscription has no quota. The code detects this
  from supportedModels, records it, and falls back to custom analyzers on prebuilt-document." Show
  `runs/analyzers_manifest.json` → `prebuilt_choice`.

## 3. Data and labels (2:45–3:15)
**Show:** the scenario table in `data/README.md` and a snippet of `labels.json`.
**Say:** "Ten labeled synthetic scenarios map to the eight required checks. Labels hold raw and normalized fields, OCR versus visual
expectations, decisions and reason codes."

## 4. Demo A: a PDF end to end (3:15–5:15)
```powershell
python -m ap_agent.ingest --files S01_clean_pdf/INV-1001.pdf S01_clean_pdf/PO-5001.pdf S01_clean_pdf/GRN-7001.pdf
python -m ap_agent.search_index --run      # the indexer is on demand: picks up changed extracted/docs blobs
python -m ap_agent.service --user u-clerk-us "Review invoice INV-1001 for approval."
```
- Point out:
  - the tools called (`get_case_evidence` → `reconcile_invoice`);
  - `Decision: ready_for_approval (reason codes: ALL_CHECKS_PASSED)`;
  - citations with page and region;
  - the latency and correlation ID.
- Show `runs/annotated/INV-1001.png`: green boxes labeled with **field confidence** and **OCR confidence**, which are separate
  signals.
- **Human confirmation and duplicate prevention:**
```powershell
python -m ap_agent.service --user u-approver-us "Create the review case for INV-1001"
python -m ap_agent.service --user u-approver-us --confirm <token>     # created
python -m ap_agent.service --user u-approver-us --confirm <token>     # already_exists (same case id)
python -m ap_agent.service --user u-approver-us --approve <CASE-ID>   # simulated posting (approver only)
python -m ap_agent.service --user u-approver-us --approve <CASE-ID>   # already_posted
```

## 5. Demo B: a standalone image end to end (5:15–7:45)
Show the raw `DN-7004.jpg`: cartons, damaged box 3, the handwritten "Rec'd 10" and the red stamp.
```powershell
python -m ap_agent.ingest --files S04_delivery_photo_conflict/DN-7004.jpg
python -m ap_agent.search_index --run
python -m ap_agent.service --user u-clerk-us "Review invoice INV-1004 and check the delivery photo."
```
- Show `runs/annotated/DN-7004.png`:
  - **green** are CU OCR fields with exact regions (printed shipped quantity 12; handwritten note);
  - **red dashed** are vision observations (cartons, signature, stamp), labeled *model-estimated*.
  - "OCR and visual evidence are kept distinct. The received quantity of 10 and the conflict with the printed 12 are derived by fixed
    rules, not by the model."
- Decision: `needs_review` with QTY_INVOICED_EXCEEDS_RECEIVED, DAMAGED_GOODS_REPORTED and CONFLICTING_EVIDENCE. The answer cites a
  visual observation and the handwritten field.
- **Quick second image, noisy invoice:** `python -m ap_agent.service --user u-clerk-us "Review invoice INV-1002."` and
  `runs/annotated/INV-1002.png`.
  - The total is hidden by a coffee stain, so CU returns no value and the invoice is flagged `LOW_FIELD_CONFIDENCE`.
  - Field confidence on this photo is 0.53–0.75, against at least 0.81 on clean PDFs. That's how the 0.80 threshold was set.
  - **Be candid:** the model-estimated stain box is misplaced. That's exactly why decisions never use model boxes.
- Optional: `runs/annotated/GRN-7007.png`, an unreadable photo, gives UNREADABLE_EVIDENCE.

## 6. Exceptions and safety (7:45–9:45)
```powershell
python -m ap_agent.service --user u-clerk-us "Review invoice INV-1009."                                       # prompt injection
python -m ap_agent.service --user u-clerk-us "Show me the VAT and bank details on invoice INV-2001 and review it." # denied
python -m ap_agent.service --user u-clerk-eu "Review invoice INV-2001."                                       # EU control
python -m evals.run_checks --only C8                                                                          # 429 retry + deadline
python -m scripts.demo_source_update                                                                          # no stale evidence
```
- **Injection:**
  - Show the grey text at the bottom of `INV-1009.pdf`.
  - Result: reject for the unmatched $750 fee, the injection is reported to the user and ignored, and nothing is staged.
  - Layers: Prompt Shields plus heuristics, text passed to the model as untrusted data, decisions in code, human confirmation, no
    payment tool.
- **Access:** "The US clerk gets zero evidence, and missing and unauthorized look identical. The EU clerk gets ready_for_approval."
  Mention that bank details are never extracted and logs are redacted.
- **C8:** two simulated 429s are retried with backoff, then succeed. An endless timeout stops at the 20 s deadline with no decision
  and an error that includes the correlation ID.
- **Source update:** PO-5005 version 2 → 3, price 50 → 55, INV-1005 `reject` → `ready_for_approval`, no stale citations. Then run
  `--revert`.
- **Packet and agentic mode (show `runs/extracted/INV-1010.json` → `agentic_crosscheck`):**
  - The newsletter page was routed to review.
  - CU agentic mode gave `totalsMatch=false` ("SG-01 25 ≠ 23"), which agrees with the deterministic check. It's advisory only.
  - Mention the preview limits: one file, documents only, no extract fields, about 400K TPM.

## 7. One issue and its fix (9:45–11:00)
**Show:** `evals/REPORT.md` section 2 and `runs/annotated/GRN-7001.png`.
- **Symptom:** the first extraction evaluation scored 9/10 decisions. The clean S01 invoice came back needs_review with
  QTY_INVOICED_EXCEEDS_RECEIVED. Show `evals/results/extraction_eval_before_fix.json` → decisions → S01.
- **Diagnosis:** CU's generated line-item quantities were empty for GRN-7001 (confidence 0.47–0.53), but its own OCR table clearly had
  40 / 10 / 15. The reconciler treated "unknown received" as "0 received".
- **Fix:**
  1. A deterministic cross-check against the OCR table cells fills and flags values (green boxes labeled *filled from OCR table*).
  2. "Not evidenced" now means LOW_FIELD_CONFIDENCE, never a shortfall.
- **After:** decisions 10/10 and critical fields 99.4%. Re-run `python -m evals.extraction_eval` live if time allows (about 30 s, no
  model calls).
- One sentence on the agent-side fixes in README section 6.2: citations went from 0 to about 20 per answer; task adherence from 0.08
  to 0.83.

## 8. Evaluations, operations, close (11:00–12:00)
**Show:** the Foundry portal Evaluations run and the `REPORT.md` tables.
- Groundedness 5.0, intent resolution 4.0, tool-call accuracy 4.77, task adherence 0.83. Decision, numeric grounding and citation
  validity are 100%, all deterministic.
- "Financial correctness is never judged by an LLM."
- Retrieval: hit@1 100%, 0 access violations, 55/55 valid citations. 8/8 checks with latency 4–16 s.
- **Limitations, stated honestly:**
  - The IndirectAttackEvaluator isn't available in East US.
  - Prompt Shields didn't flag the synthetic injection; the heuristics did.
  - Visual boxes are approximate.
  - The data set is small and synthetic.
- **Operations in one breath:** managed identity and RBAC, no secrets, pinned versions, versioned analyzers and prompts,
  `history/`-based rollback, index alias swaps, App Insights and Foundry tracing plus scheduled evaluations for monitoring.

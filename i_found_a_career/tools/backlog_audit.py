"""READ-ONLY cross-check of Career Services application folders. Writes nothing under the Career root."""
import json, sys, csv, collections, time
from pathlib import Path
root = Path(sys.argv[1]); out = Path(sys.argv[2])
sys.path.insert(0, str(root))
from i_found_a_career.storage import application_folder_name
from i_found_a_career.progress import job_progress, package_missing

def rj(p):
    try: return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception: return None

q = root/"03_job_queue"
jobs = {}   # job_id -> (queue, job, path)
dupe_records = collections.defaultdict(list)
for d in sorted(p for p in q.iterdir() if p.is_dir() and p.name != "records"):
    for f in d.glob("*.json"):
        j = rj(f)
        if not j: continue
        dupe_records[j.get("job_id", f.stem)].append(d.name)
        jobs[j.get("job_id", f.stem)] = (d.name, j, f)
folders = sorted(p for p in (root/"APPLIED").iterdir() if p.is_dir() and not p.name.startswith("."))
by_folder_jobid = collections.defaultdict(list)
rows = []
for fo in folders:
    st = rj(fo/"application_status.json") or {}
    meta = rj(fo/"job_metadata.json") or {}
    jid = st.get("job_id") or meta.get("job_id") or ""
    by_folder_jobid[jid].append(fo.name)
    rec = jobs.get(jid)
    queue, job = (rec[0], rec[1]) if rec else ("(none)", None)
    expected = None
    if job:
        try: expected = application_folder_name(job)
        except Exception: pass
    miss = package_missing(fo, st)
    submitted = bool(st.get("submitted"))
    legacy = bool(job and (str(job.get("status","")).lower()=="applied" or job.get("applied_at")))
    evidence = []
    if st.get("submitted"): evidence.append("application_status.submitted=true" + (f" @ {st.get('submitted_at','')[:19]}" if st.get("submitted_at") else " (no timestamp)"))
    if legacy: evidence.append("job record status/applied_at")
    if st.get("status") == "applied" and not st.get("submitted"): evidence.append("status=applied but submitted not true")
    badge = job_progress(root, job, queue)["badge"] if job else ""
    if not job: cls = "unmatched"
    elif miss: cls = "incomplete"
    else: cls = "complete"
    if expected and expected != fo.name: cls += "+folder-name-mismatch"
    rows.append(dict(folder=fo.name, path=str(fo), job_id=jid, title=(job or meta).get("title",""), company=(job or meta).get("company",""),
        queue=queue, badge=badge, submission_evidence="; ".join(evidence) or "none", classification=cls, missing=",".join(miss), found=(job or meta).get("created_at","")[:10]))
# duplicates: same job_id in >1 folder, or same normalized title+company
key = collections.defaultdict(list)
for r in rows: key[(r["title"].strip().lower(), r["company"].strip().lower())].append(r["folder"])
dup_groups = [v for v in key.values() if len(v) > 1]
dup_ids = {k: v for k, v in by_folder_jobid.items() if k and len(v) > 1}
# apply-queue records with no folder
apply_nofolder = []
for jid,(qn,j,f) in jobs.items():
    if qn == "apply":
        try: fo = root/"APPLIED"/application_folder_name(j)
        except Exception: fo = None
        if not fo or not fo.is_dir(): apply_nofolder.append((jid, j.get("title"), j.get("company")))
# job ids present in more than one queue folder
multi_queue = {k: v for k, v in dupe_records.items() if len(v) > 1}
# dashboard counts today
counts = collections.Counter()
for qn,(a,j,f) in [(jid,v) for jid,v in jobs.items()] and [(k, v) for k, v in jobs.items()]:
    pass
cnt = collections.Counter(job_progress(root, j, qn)["badge"] for qn,j,f in jobs.values())
with open(out/"backlog_manifest.csv","w",newline="",encoding="utf-8") as fh:
    w = csv.DictWriter(fh, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
summary = dict(folders=len(rows), classification=collections.Counter(r["classification"] for r in rows),
  badge_of_folder_jobs=collections.Counter(r["badge"] for r in rows),
  submitted_evidence=sum(1 for r in rows if "submitted=true" in r["submission_evidence"]),
  no_evidence=sum(1 for r in rows if r["submission_evidence"]=="none"),
  odd_evidence=[r["folder"] for r in rows if "but submitted not true" in r["submission_evidence"]],
  duplicate_title_company_groups=dup_groups, duplicate_job_id_folders=dup_ids,
  apply_queue_without_folder=apply_nofolder, job_ids_in_multiple_queues=multi_queue,
  all_badges_now=cnt, folders_total_on_disk=len(folders),
  non_dir_items=[p.name for p in (root/"APPLIED").iterdir() if not p.is_dir()])
print(json.dumps(summary, indent=1, default=lambda o: dict(o) if isinstance(o, collections.Counter) else str(o)))

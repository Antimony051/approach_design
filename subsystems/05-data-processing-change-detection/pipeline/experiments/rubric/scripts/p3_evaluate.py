"""Score P3: per-image crack-like and pothole calls against the labelled test images.

Inputs: labels/p3_test_images.csv (truth), the crack classifier's per-frame predictions, and the
LiDAR depression results per run (frames that see a pothole). Writes per-image calls and the metrics.
"""
import argparse, csv, json
from pathlib import Path

LIGHT = {"224507382630": "day", "225114134411": "day", "225315678290": "day", "225544878192": "day",
         "230326611730": "dusk", "230719239009": "night", "231036551193": "night"}
# First held-out run, before revision 2 (layer-4 colour features, C 0.03, >= 2 patches at p 0.5, daytime-only dev labels).
FIRST_TEST_RUN = {"crack": dict(tp=22, fp=0, fn=20, tn=17), "pothole": dict(tp=10, fp=0, fn=1, tn=48)}


def metrics(rows, key):
    tp = sum(1 for r in rows if r[key] and r[key + "_pred"])
    fp = sum(1 for r in rows if not r[key] and r[key + "_pred"])
    fn = sum(1 for r in rows if r[key] and not r[key + "_pred"])
    tn = len(rows) - tp - fp - fn
    return dict(tp=tp, fp=fp, fn=fn, tn=tn, positives=tp + fn,
                precision=round(tp / (tp + fp), 3) if tp + fp else None,
                recall=round(tp / (tp + fn), 3) if tp + fn else None)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--labels", type=Path, required=True)
    ap.add_argument("--cracks", type=Path, required=True)
    ap.add_argument("--depressions", type=Path, required=True, help="folder of per-run p3_depressions.py outputs")
    ap.add_argument("--training", type=Path, required=True, help="crack_training.json")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    pred = {(r["run"], r["frame"]): r for r in csv.DictReader(open(a.cracks))}
    dep = {}
    rows = []
    for r in csv.DictReader(open(a.labels)):
        run = r["run"]
        if run not in dep:
            f = a.depressions / f"{run}.json"
            dep[run] = json.loads(f.read_text()) if f.exists() else None
        d = dep[run]
        p = pred[(run, r["frame"])]
        posed = d is not None and int(r["frame"]) in d["posed_frames"]
        rows.append(dict(run=run, frame=int(r["frame"]), split=r["split"], light=LIGHT[run[9:21]],
                         crack=int(r["crack"]), pothole=int(r["pothole"]),
                         nuisance_only=int(r["crack"] == "0" and r["pothole"] == "0"),
                         crack_pred=int(p["crack_pred"]), crack_max_patch_p=float(p["max_patch_p"]),
                         crack_patches=int(p["n_crack_patches"]),
                         pothole_pred=int(d is not None and r["frame"] in d["frames_with_pothole"]),
                         posed=int(posed), notes=r["notes"]))
    test = [r for r in rows if r["split"] == "test"]
    dev = [r for r in rows if r["split"] == "dev"]
    nuis = [r for r in test if r["nuisance_only"]]
    res = dict(
        test_images=len(test), nuisance_only_images=len(nuis),
        distinct_test_potholes=len({r["run"] for r in test if r["pothole"]}),
        crack=metrics(test, "crack"), pothole=metrics(test, "pothole"),
        nuisance_false_positives=dict(crack=sum(r["crack_pred"] for r in nuis), pothole=sum(r["pothole_pred"] for r in nuis)),
        by_light={L: dict(images=len(g), crack=metrics(g, "crack"), pothole=metrics(g, "pothole"))
                  for L in ("day", "dusk", "night") for g in [[r for r in test if r["light"] == L]] if g},
        dev_end_snippet=dict(images=len(dev), crack=metrics(dev, "crack"), pothole=metrics(dev, "pothole")),
        first_test_run=FIRST_TEST_RUN,
        crack_threshold_sensitivity_post_hoc=[
            dict(patch_p=t, **metrics([dict(r, crack_pred=int(r["crack_max_patch_p"] >= t)) for r in test], "crack"))
            for t in (0.5, 0.6, 0.7, 0.8)],
        crack_model={k: v for k, v in json.loads(a.training.read_text()).items() if k != "lofo_frames"},
        pothole_rule=next(d["rule"] for d in dep.values() if d),
        potholes_found={run: d["potholes"] for run, d in dep.items() if d and d["potholes"]},
    )
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "p3_results.json").write_text(json.dumps(res, indent=1))
    with open(a.out / "p3_per_image.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)
    for k in ("crack", "pothole"):
        m = res[k]
        print(f"{k:8s} P {m['precision']} R {m['recall']}  TP {m['tp']} FP {m['fp']} FN {m['fn']} TN {m['tn']}")
    print("nuisance-only images", len(nuis), "false positives", res["nuisance_false_positives"])


if __name__ == "__main__":
    main()

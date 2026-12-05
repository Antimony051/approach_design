"""P3 crack cue: frozen ImageNet ResNet18 features on 224 px patches plus a logistic regression.

Each 1640x1232 frame is cut into a 7 x 5 grid of 224 px patches; the 22 patches that are at least 80%
clear of the operator/mast are kept. A patch is described by the mean- and max-pooled layer-3 features of
a frozen ResNet18, averaged over the 8 flips/rotations of the patch. Patches are grayscale, lightly
blurred and exposure-stretched first. A logistic regression trained on hand-labelled dev patches gives a
crack probability per patch, and a frame is crack-like when at least MIN_PATCHES patch reaches PATCH_P.

  train    fit on labels/p3_dev_patches.txt, report leave-one-frame-out results, save the model
  predict  score frames listed in a CSV (run, frame) and write per-frame patch probabilities
"""
import argparse, csv, json, sys
from pathlib import Path
import numpy as np, cv2

PATCH, COLS, ROWS = 224, 7, 5
IMG_W, IMG_H = 1640, 1232
X0, Y0 = (IMG_W - COLS * PATCH) // 2, (IMG_H - ROWS * PATCH) // 2
OPERATOR = [[.425, 0], [.567, 0], [.570, .122], [.636, .190], [.675, .285], [.683, .480],
            [.654, .563], [.611, .655], [.570, .750], [.563, .805], [.530, .839],
            [.425, .848], [.397, .785], [.373, .718], [.330, .649], [.270, .587],
            [.269, .394], [.297, .337], [.331, .258], [.361, .162], [.421, .084]]
C_REG = 0.01
PATCH_P = 0.7
MIN_PATCHES = 1
BLUR_SIGMA = 1.5


def patch_grid():
    mask = np.ones((IMG_H, IMG_W), np.uint8)
    cv2.fillPoly(mask, [np.rint(np.asarray(OPERATOR) * [IMG_W, IMG_H]).astype(np.int32)], 0)
    out = []
    for r in range(ROWS):
        for c in range(COLS):
            x, y = X0 + c * PATCH, Y0 + r * PATCH
            if mask[y:y + PATCH, x:x + PATCH].mean() >= 0.8:
                out.append((r * COLS + c, x, y))
    return out


GRID = patch_grid()


def load_patches(frames_dir, run, frame):
    img = cv2.imread(str(Path(frames_dir) / run / f"frame_{int(frame):08d}.jpg"))
    if img is None:
        raise FileNotFoundError(f"{run} frame {frame}")
    # Grayscale removes the dusk/night colour cast, the blur suppresses the high-ISO chroma noise,
    # and a percentile stretch equalises exposure; cracks stay several pixels wide at this scale.
    g = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32), (0, 0), BLUR_SIGMA)
    lo, hi = np.percentile(g, [1, 99.5])
    g = np.clip((g - lo) / max(hi - lo, 1), 0, 1) ** 0.7
    img = np.repeat(g[..., None], 3, axis=2).astype(np.float32)
    return [img[y:y + PATCH, x:x + PATCH] for _, x, y in GRID]


class Features:
    def __init__(self):
        import torch, torchvision
        self.torch = torch
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        net = torchvision.models.resnet18(weights="IMAGENET1K_V1").eval().to(self.dev)
        self.body = torch.nn.Sequential(*list(net.children())[:-3])   # up to layer3 (256 channels, 14x14)
        self.mean = torch.tensor([0.485, 0.456, 0.406], device=self.dev).view(1, 3, 1, 1)
        self.std = torch.tensor([0.229, 0.224, 0.225], device=self.dev).view(1, 3, 1, 1)

    def __call__(self, patches):
        t = self.torch
        with t.no_grad():
            x = t.from_numpy(np.stack(patches)).permute(0, 3, 1, 2).to(self.dev)
            acc = 0
            for v in [t.rot90(v, k, (2, 3)) for v in (x, t.flip(x, (3,))) for k in range(4)]:
                fm = self.body((v - self.mean) / self.std)
                acc = acc + t.cat([fm.mean((2, 3)), fm.amax((2, 3))], 1)
            return (acc / 8).cpu().numpy()


def read_patch_labels(path):
    rows = []
    for line in open(path):
        if line.startswith("#") or not line.strip():
            continue
        run, frame, *labs = line.split()
        d = dict(lab.split(":") for lab in labs)
        rows.append((f"20261128T{run}Z_button", int(frame), {k: int(v) for k, v in d.items()}))
    return rows


def fit(X, y):
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler
    from sklearn.pipeline import make_pipeline
    return make_pipeline(StandardScaler(), LogisticRegression(C=C_REG, max_iter=5000)).fit(X, y)


def train(args):
    from sklearn.metrics import roc_auc_score
    feat = Features()
    X, y, g, meta = [], [], [], []
    for gi, (run, frame, labs) in enumerate(read_patch_labels(args.labels)):
        patches = load_patches(args.frames, run, frame)
        F = feat(patches)
        for (pid, _, _), f in zip(GRID, F):
            lab = labs.get("all", labs.get(str(pid)))
            if lab is None:
                continue
            X.append(f); y.append(lab); g.append(gi); meta.append((run, frame, pid))
    X, y, g = np.array(X), np.array(y), np.array(g)
    lofo = np.zeros(len(y))
    for gi in np.unique(g):
        m = fit(X[g != gi], y[g != gi])
        lofo[g == gi] = m.predict_proba(X[g == gi])[:, 1]
    frames = {}
    for (run, frame, pid), p, lab in zip(meta, lofo, y):
        f = frames.setdefault((run, frame), dict(n_pos=0, crack=0, n=0))
        f["n"] += 1; f["n_pos"] += int(p >= PATCH_P); f["crack"] |= int(lab)
    img = [dict(run=r, frame=fr, **v) for (r, fr), v in frames.items()]
    for k in (1, 2, 3):
        tp = sum(1 for f in img if f["crack"] and f["n_pos"] >= k); fp = sum(1 for f in img if not f["crack"] and f["n_pos"] >= k)
        print(f"dev LOFO image rule >= {k} patches: TP {tp}/{sum(f['crack'] for f in img)}, FP {fp}/{sum(1 - f['crack'] for f in img)}")
    model = fit(X, y)
    sc, lr = model.named_steps["standardscaler"], model.named_steps["logisticregression"]
    args.out.mkdir(parents=True, exist_ok=True)
    np.savez(args.out / "crack_model.npz", mean=sc.mean_, scale=sc.scale_, coef=lr.coef_[0], intercept=lr.intercept_)
    summary = dict(backbone="torchvision resnet18 IMAGENET1K_V1, frozen; layer3 mean+max pooled; 8 dihedral views",
                   patch_px=PATCH, patches_per_frame=len(GRID), C=C_REG, patch_threshold=PATCH_P, min_patches=MIN_PATCHES,
                   dev_frames=len(frames), dev_patches=int(len(y)), dev_positive_patches=int(y.sum()),
                   lofo_patch_auc=round(float(roc_auc_score(y, lofo)), 4),
                   lofo_patch_accuracy=round(float(np.mean((lofo >= PATCH_P) == y)), 4),
                   lofo_frames=img)
    (args.out / "crack_training.json").write_text(json.dumps(summary, indent=1))
    print({k: v for k, v in summary.items() if k != "lofo_frames"})


def predict(args):
    d = np.load(args.model)
    feat = Features()
    rows = list(csv.DictReader(open(args.images)))
    with open(args.out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["run", "frame", "n_crack_patches", "max_patch_p", "crack_pred", "patch_p"])
        for r in rows:
            F = feat(load_patches(args.frames, r["run"], r["frame"]))
            z = ((F - d["mean"]) / d["scale"]) @ d["coef"] + d["intercept"][0]
            p = 1 / (1 + np.exp(-z))
            n = int((p >= PATCH_P).sum())
            w.writerow([r["run"], r["frame"], n, round(float(p.max()), 4), int(n >= MIN_PATCHES),
                        " ".join(f"{pid}:{q:.3f}" for (pid, _, _), q in zip(GRID, p))])
    print("wrote", args.out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train"); t.add_argument("--labels", type=Path, required=True)
    t.add_argument("--frames", type=Path, required=True); t.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("predict"); p.add_argument("--model", type=Path, required=True)
    p.add_argument("--images", type=Path, required=True); p.add_argument("--frames", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    train(a) if a.cmd == "train" else predict(a)


if __name__ == "__main__":
    main()

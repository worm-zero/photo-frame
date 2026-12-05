"""The AI suggestions. Both models run on this computer; no photos are sent anywhere.

* Orientation: a ResNeXt-50 model trained to tell which way up a photo is
  (check_orientation by Vladimir Iglovikov, Apache 2.0), converted to ONNX.
* "Not interesting" (optional): OpenAI's CLIP via open_clip, comparing each photo
  with descriptions such as "a photo of a whiteboard" or "a photo of people".
"""

import os
import urllib.request

import numpy as np
from PIL import Image

ORIENTATION_URL = (
    "https://github.com/worm-zero/photo-frame/releases/download/review-model-1/orientation-resnext50.onnx"
)
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def _download(url: str, dest: str, progress):
    if os.path.exists(dest):
        return
    progress("Downloading the orientation model (about 90 MB, one time only)…")
    tmp = dest + ".part"
    urllib.request.urlretrieve(url, tmp)
    os.replace(tmp, dest)


class OrientationModel:
    """Predicts how far a photo has been turned. Class k means the picture appears turned
    k quarter-turns anticlockwise, so it needs k quarter-turns clockwise to fix."""

    def __init__(self, model_dir: str, progress):
        import onnxruntime as ort

        path = os.path.join(model_dir, "orientation-resnext50.onnx")
        _download(ORIENTATION_URL, path, progress)
        self.session = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name

    @staticmethod
    def _prepare(img: Image.Image) -> np.ndarray:
        img = img.convert("RGB").resize((224, 224), Image.BILINEAR)
        a = (np.asarray(img, dtype=np.float32) / 255.0 - MEAN) / STD
        return a.transpose(2, 0, 1)

    def predict(self, images: list) -> list:
        """For each image: (degrees clockwise to fix it, confidence)."""
        batch = np.stack([self._prepare(i) for i in images]).astype(np.float32)
        logits = self.session.run(None, {self.input: batch})[0]
        e = np.exp(logits - logits.max(axis=1, keepdims=True))
        probs = e / e.sum(axis=1, keepdims=True)
        out = []
        for p in probs:
            k = int(p.argmax())
            out.append(((k * 90) % 360, float(p[k])))
        return out


# Descriptions for the "not interesting" check. The score is how much of the AI's
# belief goes to the second group.
KEEP = [
    "a photo of people",
    "a family photo",
    "a photo of a child",
    "a landscape photo",
    "a holiday photo",
    "a photo of a pet",
    "a photo of a building",
    "a photo of food",
    "a photo of a car",
    "a photo of flowers or a garden",
    "a photo of a party or celebration",
    "a photo of the sea or a beach",
]
NOT_INTERESTING = [
    "a photo of a whiteboard",
    "a photo of handwritten notes",
    "a photo of a notepad",
    "a photo of a printed document",
    "a photo of a receipt",
    "a screenshot",
    "a photo of a computer screen",
    "a photo of a letter or form",
    "a diagram or chart",
    "an icon or logo",
    "a web graphic or banner",
]


class DocumentModel:
    """Optional: needs `pip install -r requirements-ai.txt` (PyTorch and open_clip)."""

    def __init__(self, progress):
        import open_clip
        import torch

        progress("Loading the 'not interesting' model (first time: about 600 MB download)…")
        self.torch = torch
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(
            "ViT-B-32", pretrained="laion2b_s34b_b79k"
        )
        self.model.eval()
        tokenizer = open_clip.get_tokenizer("ViT-B-32")
        with torch.no_grad():
            t = self.model.encode_text(tokenizer(KEEP + NOT_INTERESTING))
            self.text = t / t.norm(dim=-1, keepdim=True)

    def predict(self, images: list) -> list:
        """For each image: (score 0..1 that it isn't a real photo, best matching description)."""
        torch = self.torch
        with torch.no_grad():
            batch = torch.stack([self.preprocess(i.convert("RGB")) for i in images])
            f = self.model.encode_image(batch)
            f = f / f.norm(dim=-1, keepdim=True)
            probs = (100.0 * f @ self.text.T).softmax(dim=-1).numpy()
        out = []
        labels = KEEP + NOT_INTERESTING
        for p in probs:
            score = float(p[len(KEEP):].sum())
            out.append((score, labels[int(p.argmax())]))
        return out


def run(store, thumb_path_of, model_dir: str, progress, batch_size: int = 16, spot_not_interesting: bool = False):
    """Adds suggestions for every photo that has a preview but no suggestion yet.
    The "not interesting" check only runs when switched on in data\\config.json."""
    orient = OrientationModel(model_dir, progress)
    docs = None
    if not spot_not_interesting:
        store.set_meta("doc_model", "off (switched off in settings)")
    else:
        try:
            docs = DocumentModel(progress)
        except Exception as e:  # noqa: BLE001 - optional extra
            store.set_meta("doc_model", f"off ({type(e).__name__})")
        else:
            store.set_meta("doc_model", "on")

    if docs:
        todo = store.query("SELECT id FROM photos WHERE thumb = 1 AND (ai_rot IS NULL OR ai_doc IS NULL)")
    else:
        todo = store.query("SELECT id FROM photos WHERE thumb = 1 AND ai_rot IS NULL")
    total = len(todo)
    for start in range(0, total, batch_size):
        rows = todo[start:start + batch_size]
        images, ids = [], []
        for r in rows:
            try:
                with Image.open(thumb_path_of(r["id"])) as im:
                    images.append(im.convert("RGB"))
                ids.append(r["id"])
            except Exception:  # noqa: BLE001
                store.execute("UPDATE photos SET thumb = -1 WHERE id = ?", (r["id"],))
        if not images:
            continue
        rot = orient.predict(images)
        doc = docs.predict(images) if docs else [(None, None)] * len(images)
        for pid, (deg, conf), (score, label) in zip(ids, rot, doc):
            store.execute(
                "UPDATE photos SET ai_rot = ?, ai_rot_conf = ?, ai_doc = COALESCE(?, ai_doc), "
                "ai_doc_label = COALESCE(?, ai_doc_label) WHERE id = ?",
                (deg, conf, score, label, pid),
            )
        progress(f"Looking at your photos… {min(start + batch_size, total):,} of {total:,}")

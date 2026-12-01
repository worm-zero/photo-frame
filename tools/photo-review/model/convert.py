"""Builds orientation-resnext50.onnx from check_orientation's published weights.

Run by the "Publish review model" GitHub workflow (CPU-only PyTorch). The weights are loaded in
PyTorch's safe mode (tensors only), so nothing in the downloaded file can run code.
"""

import io
import sys
import urllib.request
import zipfile

import numpy as np
import onnxruntime as ort
import timm
import torch

WEIGHTS = "https://github.com/ternaus/check_orientation/releases/download/v0.0.3/2020-11-16_resnext50_32x4d.zip"
OUT = sys.argv[1] if len(sys.argv) > 1 else "orientation-resnext50.onnx"

with urllib.request.urlopen(WEIGHTS) as r:
    z = zipfile.ZipFile(io.BytesIO(r.read()))
name = next(n for n in z.namelist() if n.endswith(".pth"))
checkpoint = torch.load(io.BytesIO(z.read(name)), map_location="cpu", weights_only=True)
state = {k[len("model."):] if k.startswith("model.") else k: v for k, v in checkpoint["state_dict"].items()}

model = timm.create_model("resnext50_32x4d.fb_swsl_ig1b_ft_in1k", pretrained=False, num_classes=4)
model.load_state_dict(state, strict=True)
model.eval()

x = torch.randn(2, 3, 224, 224)
torch.onnx.export(
    model, x, OUT, input_names=["image"], output_names=["logits"],
    dynamic_axes={"image": {0: "batch"}, "logits": {0: "batch"}}, opset_version=17, dynamo=False,
)
with torch.no_grad():
    expected = model(x).numpy()
got = ort.InferenceSession(OUT, providers=["CPUExecutionProvider"]).run(None, {"image": x.numpy()})[0]
diff = float(np.abs(expected - got).max())
print(f"ONNX matches PyTorch to within {diff:.2e}")
assert diff < 1e-3, "converted model doesn't match"

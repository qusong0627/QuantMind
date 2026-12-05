"""NativeTFT P3 机构验证：IC / RankIC 损失与 AMP 路径。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import torch

_REPO = Path(__file__).resolve().parents[2]
_TRAINING = _REPO / "docker" / "training"
if str(_TRAINING) not in sys.path:
    sys.path.insert(0, str(_TRAINING))
_PATH = _TRAINING / "model_trainers" / "trainers_dl.py"
_spec = importlib.util.spec_from_file_location("qm_trainers_dl", _PATH)
trainers_dl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(trainers_dl)

_ic_loss = trainers_dl._ic_loss
_batch_loss = trainers_dl._native_tft_batch_loss


def test_ic_loss_perfect_positive_is_zero():
    pred = torch.tensor([1.0, 2.0, 3.0, 4.0])
    assert float(_ic_loss(pred, pred)) == pytest.approx(0.0, abs=1e-6)


def test_ic_loss_negative_is_two():
    pred = torch.tensor([4.0, 3.0, 2.0, 1.0])
    label = torch.tensor([1.0, 2.0, 3.0, 4.0])
    assert float(_ic_loss(pred, label)) == pytest.approx(2.0, abs=1e-6)


def test_ic_loss_constant_is_zero_not_nan():
    pred = torch.ones(8, requires_grad=True)
    label = torch.arange(8, dtype=torch.float32)
    loss = _ic_loss(pred, label)
    assert float(loss) == 0.0
    loss.backward()


def test_rank_ic_loss_monotonic_nonlinear():
    pred = torch.tensor([1.0, 4.0, 9.0, 16.0])
    label = torch.tensor([1.0, 2.0, 3.0, 4.0])
    # 线性相关不完美，但秩相关是完美正相关
    assert float(_ic_loss(pred, label, rank=True)) == pytest.approx(0.0, abs=1e-6)


def test_ic_loss_gradient_is_finite():
    pred = torch.tensor([0.2, -0.1, 0.3, 0.0], requires_grad=True)
    label = torch.tensor([0.1, -0.2, 0.4, 0.0])
    loss = _ic_loss(pred, label)
    loss.backward()
    assert pred.grad is not None
    assert torch.isfinite(pred.grad).all()


@pytest.mark.gpu
def test_amp_gradscaler_ic_step():
    if not torch.cuda.is_available():
        pytest.skip("CUDA 不可用")
    device = torch.device("cuda")
    model = torch.nn.Linear(3, 1).to(device)
    opt = torch.optim.Adam(model.parameters(), lr=1e-3)
    scaler = torch.amp.GradScaler("cuda")
    x = torch.randn(32, 3, device=device)
    y = torch.randn(32, device=device)
    for _ in range(2):
        opt.zero_grad()
        with torch.amp.autocast("cuda"):
            pred = model(x).squeeze(-1)
            loss = _ic_loss(pred, y)
        scaler.scale(loss).backward()
        scaler.unscale_(opt)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        scaler.step(opt)
        scaler.update()
    assert all(torch.isfinite(p).all() for p in model.parameters())


def test_batch_loss_dispatch_mse_ic_rank_ic():
    import torch.nn as nn

    pred = torch.tensor([0.1, 0.2, 0.3, 0.4])
    label = torch.tensor([0.4, 0.3, 0.2, 0.1])
    mse = nn.MSELoss()
    assert float(_batch_loss("mse", pred, label, mse)) == pytest.approx(float(mse(pred, label)))
    assert float(_batch_loss("ic", pred, label, mse)) == pytest.approx(2.0, abs=1e-6)
    assert float(_batch_loss("rank_ic", pred, label, mse)) == pytest.approx(2.0, abs=1e-6)

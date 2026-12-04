"""
입경 예측 대리모델(surrogate) 4종 — numpy/scipy만 사용

모든 모델은 같은 인터페이스를 가집니다.
    model.fit(X, y)      X: (n, d) [0,1] 정규화 입력, y: ln(입경)
    model.predict(X)  -> (평균, 표준편차)  — ln(입경) 스케일

표준편차는 베이지안 최적화의 기대 개선(EI) 계산에 쓰입니다.
- Gaussian Process   : 사후 분산
- Polynomial (2차)   : 베이지안 리지 회귀의 예측 분산
- Random Forest      : 트리 간 예측 편차
- XGBoost            : 부트스트랩 앙상블(8개) 간 예측 편차
  (xgboost 패키지가 설치되어 있으면 그것을, 없으면 같은 알고리즘의 numpy 구현을 씁니다)
"""

from __future__ import annotations

import math
from itertools import combinations_with_replacement

import numpy as np
from scipy.optimize import minimize

try:  # 선택 사항
    import xgboost as _xgb  # type: ignore
except Exception:  # pragma: no cover
    _xgb = None


class _Standardize:
    def _fit_y(self, y):
        y = np.asarray(y, float)
        self.y_mean, self.y_std = float(y.mean()), float(y.std()) or 1.0
        return (y - self.y_mean) / self.y_std

    def _out(self, mu, sd):
        return mu * self.y_std + self.y_mean, sd * self.y_std


# ---------------------------------------------------------------------------
# 1. Gaussian Process (Matérn 5/2, ARD)
# ---------------------------------------------------------------------------

def _matern52(A, B, ls, var):
    d = np.sqrt(np.maximum(((A[:, None, :] - B[None, :, :]) / ls) ** 2, 0).sum(-1))
    s5 = math.sqrt(5) * d
    return var * (1 + s5 + 5 / 3 * d ** 2) * np.exp(-s5)


class GaussianProcess(_Standardize):
    name = "Gaussian Process"

    def fit(self, X, y, restarts: int = 6, seed: int = 0):
        self.X = np.asarray(X, float)
        self.y = self._fit_y(y)
        dim = self.X.shape[1]
        rng = np.random.default_rng(seed)

        def nll(theta):
            ls, var, noise = np.exp(theta[:dim]), np.exp(theta[dim]), np.exp(theta[dim + 1])
            K = _matern52(self.X, self.X, ls, var) + (noise + 1e-8) * np.eye(len(self.X))
            try:
                L = np.linalg.cholesky(K)
            except np.linalg.LinAlgError:
                return 1e10
            a = np.linalg.solve(L.T, np.linalg.solve(L, self.y))
            return 0.5 * self.y @ a + np.log(np.diag(L)).sum()

        bounds = [(math.log(0.05), math.log(5.0))] * dim + [
            (math.log(0.05), math.log(10.0)), (math.log(1e-4), math.log(0.5))]
        best = None
        for i in range(restarts):
            x0 = ([math.log(0.5)] * dim + [0.0, math.log(0.01)]) if i == 0 else \
                [rng.uniform(lo, hi) for lo, hi in bounds]
            res = minimize(nll, x0, method="L-BFGS-B", bounds=bounds)
            if best is None or res.fun < best.fun:
                best = res
        t = best.x
        self.ls, self.var, self.noise = np.exp(t[:dim]), np.exp(t[dim]), np.exp(t[dim + 1])
        K = _matern52(self.X, self.X, self.ls, self.var) + (self.noise + 1e-8) * np.eye(len(self.X))
        self.L = np.linalg.cholesky(K)
        self.alpha = np.linalg.solve(self.L.T, np.linalg.solve(self.L, self.y))
        return self

    def predict(self, Xs):
        Ks = _matern52(np.asarray(Xs, float), self.X, self.ls, self.var)
        mu = Ks @ self.alpha
        v = np.linalg.solve(self.L, Ks.T)
        var = np.maximum(self.var - (v ** 2).sum(0), 1e-12)
        return self._out(mu, np.sqrt(var))


# ---------------------------------------------------------------------------
# 2. Polynomial Regression (2차 + 교호작용, 베이지안 리지)
# ---------------------------------------------------------------------------

class PolynomialRegression(_Standardize):
    """φ(x) = [1, x_i, x_i·x_j] 에 대한 베이지안 리지 회귀.
    정규화 세기(α)와 잡음 정밀도(β)는 증거 최대화(MacKay)로 정합니다."""

    name = "Polynomial Regression"

    def __init__(self, degree: int = 2):
        self.degree = degree

    def _phi(self, X):
        X = np.asarray(X, float) - 0.5  # 중심화
        cols = [np.ones(len(X))]
        d = X.shape[1]
        for deg in range(1, self.degree + 1):
            for idx in combinations_with_replacement(range(d), deg):
                cols.append(np.prod(X[:, idx], axis=1))
        return np.column_stack(cols)

    def fit(self, X, y):
        y = self._fit_y(y)
        P = self._phi(X)
        n, M = P.shape
        alpha, beta = 1.0, 10.0
        PtP, Pty = P.T @ P, P.T @ y
        for _ in range(100):
            S = np.linalg.inv(alpha * np.eye(M) + beta * PtP)
            m = beta * S @ Pty
            gamma = M - alpha * np.trace(S)
            alpha_new = gamma / max(m @ m, 1e-12)
            resid = y - P @ m
            beta_new = max(n - gamma, 1e-3) / max(resid @ resid, 1e-12)
            alpha_new, beta_new = np.clip(alpha_new, 1e-4, 1e4), np.clip(beta_new, 1e-2, 1e4)
            done = abs(alpha_new - alpha) < 1e-6 * alpha and abs(beta_new - beta) < 1e-6 * beta
            alpha, beta = alpha_new, beta_new
            if done:
                break
        self.alpha, self.beta = alpha, beta
        self.S = np.linalg.inv(alpha * np.eye(M) + beta * PtP)
        self.m = beta * self.S @ Pty
        return self

    def predict(self, Xs):
        P = self._phi(Xs)
        mu = P @ self.m
        var = 1 / self.beta + np.einsum("ij,jk,ik->i", P, self.S, P)
        return self._out(mu, np.sqrt(var))


# ---------------------------------------------------------------------------
# 3. 회귀 트리 (Random Forest / XGBoost 공용)
# ---------------------------------------------------------------------------

class _Tree:
    """1·2차 기울기(g, h)로 분할하는 회귀 트리.
    g = -y, h = 1, λ = 0 이면 분산 감소 기준의 CART(Random Forest)와 같고,
    잎 값은 -G/(H+λ) 입니다(XGBoost)."""

    def __init__(self, max_depth, min_leaf, max_features, lam, gamma, rng):
        self.max_depth, self.min_leaf, self.max_features = max_depth, min_leaf, max_features
        self.lam, self.gamma, self.rng = lam, gamma, rng

    def fit(self, X, g, h):
        self.feat, self.thr, self.left, self.right, self.value = [], [], [], [], []
        self._grow(X, g, h, np.arange(len(X)), 0)
        self.feat = np.array(self.feat); self.thr = np.array(self.thr)
        self.left = np.array(self.left); self.right = np.array(self.right)
        self.value = np.array(self.value)
        return self

    def _new(self):
        for a in (self.feat, self.thr, self.left, self.right, self.value):
            a.append(-1 if a is not self.thr and a is not self.value else 0.0)
        return len(self.feat) - 1

    def _grow(self, X, g, h, idx, depth):
        node = self._new()
        G, H = g[idx].sum(), h[idx].sum()
        self.value[node] = -G / (H + self.lam)
        if depth >= self.max_depth or len(idx) < 2 * self.min_leaf:
            return node
        d = X.shape[1]
        feats = self.rng.choice(d, size=min(self.max_features, d), replace=False)
        parent = G * G / (H + self.lam)
        best = (self.gamma * 2 + 1e-12, None, None)  # gain 은 ½ 계수 생략
        for f in feats:
            order = idx[np.argsort(X[idx, f], kind="stable")]
            xs = X[order, f]
            gl, hl = np.cumsum(g[order])[:-1], np.cumsum(h[order])[:-1]
            gr, hr = G - gl, H - hl
            k = np.arange(1, len(order))
            ok = (xs[1:] > xs[:-1]) & (k >= self.min_leaf) & (len(order) - k >= self.min_leaf)
            if not ok.any():
                continue
            gain = gl ** 2 / (hl + self.lam) + gr ** 2 / (hr + self.lam) - parent
            gain[~ok] = -np.inf
            j = int(np.argmax(gain))
            if gain[j] > best[0]:
                best = (gain[j], f, (xs[j] + xs[j + 1]) / 2)
        if best[1] is None:
            return node
        _, f, t = best
        mask = X[idx, f] <= t
        self.feat[node], self.thr[node] = int(f), float(t)
        self.left[node] = self._grow(X, g, h, idx[mask], depth + 1)
        self.right[node] = self._grow(X, g, h, idx[~mask], depth + 1)
        return node

    def predict(self, X):
        node = np.zeros(len(X), dtype=int)
        for _ in range(self.max_depth + 1):
            f = self.feat[node]
            inner = f >= 0
            if not inner.any():
                break
            go_left = X[np.arange(len(X)), np.where(inner, f, 0)] <= self.thr[node]
            node = np.where(inner, np.where(go_left, self.left[node], self.right[node]), node)
        return self.value[node]


# ---------------------------------------------------------------------------
# 4. Random Forest
# ---------------------------------------------------------------------------

class RandomForest(_Standardize):
    name = "Random Forest"

    def __init__(self, n_trees=200, max_depth=10, min_leaf=2, max_features=2, seed=0):
        self.n_trees, self.max_depth, self.min_leaf = n_trees, max_depth, min_leaf
        self.max_features, self.seed = max_features, seed

    def fit(self, X, y):
        X = np.asarray(X, float)
        y = self._fit_y(y)
        rng = np.random.default_rng(self.seed)
        n = len(X)
        self.trees = []
        for _ in range(self.n_trees):
            b = rng.integers(0, n, n)
            t = _Tree(self.max_depth, self.min_leaf, self.max_features, 0.0, 0.0, rng)
            self.trees.append(t.fit(X[b], -y[b], np.ones(n)))
        return self

    def predict(self, Xs):
        Xs = np.asarray(Xs, float)
        P = np.stack([t.predict(Xs) for t in self.trees])
        return self._out(P.mean(0), P.std(0) + 0.05)


# ---------------------------------------------------------------------------
# 5. XGBoost (2차 기울기 부스팅 + L2 잎 규제 + 행/열 샘플링)
# ---------------------------------------------------------------------------

class _Booster:
    def __init__(self, n_estimators, learning_rate, max_depth, lam, gamma, subsample,
                 colsample, min_leaf, rng):
        self.n, self.lr, self.depth, self.lam, self.gamma = n_estimators, learning_rate, max_depth, lam, gamma
        self.subsample, self.colsample, self.min_leaf, self.rng = subsample, colsample, min_leaf, rng

    def fit(self, X, y):
        n, d = X.shape
        self.base = float(y.mean())
        pred = np.full(n, self.base)
        mf = max(1, int(round(self.colsample * d)))
        self.trees = []
        for _ in range(self.n):
            g, h = pred - y, np.ones(n)  # 제곱 오차의 1·2차 기울기
            rows = self.rng.random(n) < self.subsample
            if rows.sum() < 2:
                rows[:] = True
            t = _Tree(self.depth, self.min_leaf, mf, self.lam, self.gamma, self.rng).fit(X[rows], g[rows], h[rows])
            pred += self.lr * t.predict(X)
            self.trees.append(t)
        return self

    def predict(self, X):
        return self.base + self.lr * sum(t.predict(X) for t in self.trees)


class XGBoostRegressor(_Standardize):
    name = "XGBoost"

    def __init__(self, n_models=8, n_estimators=150, learning_rate=0.1, max_depth=3,
                 reg_lambda=1.0, gamma=0.0, subsample=0.8, colsample=0.75, min_leaf=1, seed=0):
        self.n_models = n_models
        self.params = dict(n_estimators=n_estimators, learning_rate=learning_rate, max_depth=max_depth,
                           lam=reg_lambda, gamma=gamma, subsample=subsample, colsample=colsample,
                           min_leaf=min_leaf)
        self.seed = seed
        self.backend = "xgboost" if _xgb is not None else "numpy"

    def fit(self, X, y):
        X = np.asarray(X, float)
        y = self._fit_y(y)
        rng = np.random.default_rng(self.seed)
        n = len(X)
        self.models = []
        for i in range(self.n_models):
            b = rng.integers(0, n, n) if i else np.arange(n)  # 첫 모델은 전체 데이터
            if _xgb is not None:
                p = self.params
                mdl = _xgb.XGBRegressor(
                    n_estimators=p["n_estimators"], learning_rate=p["learning_rate"], max_depth=p["max_depth"],
                    reg_lambda=p["lam"], gamma=p["gamma"], subsample=p["subsample"],
                    colsample_bytree=p["colsample"], min_child_weight=p["min_leaf"],
                    random_state=int(rng.integers(1 << 30)), verbosity=0)
                mdl.fit(X[b], y[b])
            else:
                mdl = _Booster(**self.params, rng=rng).fit(X[b], y[b])
            self.models.append(mdl)
        return self

    def predict(self, Xs):
        Xs = np.asarray(Xs, float)
        P = np.stack([m.predict(Xs) for m in self.models])
        return self._out(P.mean(0), P.std(0) + 0.05)


# ---------------------------------------------------------------------------
# 등록부
# ---------------------------------------------------------------------------

MODELS = {
    "gp": ("Gaussian Process", GaussianProcess),
    "poly": ("Polynomial Regression (2차)", PolynomialRegression),
    "rf": ("Random Forest", RandomForest),
    "xgb": ("XGBoost", XGBoostRegressor),
}
DEFAULT_MODEL = "gp"


def make_model(key: str):
    if key not in MODELS:
        raise ValueError(f"알 수 없는 모델: {key} (선택: {', '.join(MODELS)})")
    return MODELS[key][1]()


def model_label(key: str) -> str:
    return MODELS[key][0]

"""Prefix-only path geometry, change detection and allocation agents."""

import numpy as np
from scipy.spatial.distance import cdist
from scipy.special import gammaln, logsumexp
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler


def bocpd(series, hazard=1 / 48):
    """Normal-inverse-gamma update with Student-t predictive distribution."""
    p = np.zeros(1)
    mu, k, a, b = map(lambda x: np.array([x]), [0.0, 1.0, 2.0, 1.0])
    for y in series:
        v = 2 * a
        s2 = b * (k + 1) / (a * k)
        ll = gammaln((v + 1) / 2) - gammaln(v / 2) - 0.5 * np.log(v * np.pi * s2)
        ll -= (v + 1) / 2 * np.log1p((y - mu) ** 2 / (v * s2))
        joint = p + ll
        p = np.r_[logsumexp(joint) + np.log(hazard), joint + np.log1p(-hazard)]
        p -= logsumexp(p)
        b = np.r_[1.0, b + k * (y - mu) ** 2 / (2 * (k + 1))]
        mu = np.r_[0.0, (k * mu + y) / (k + 1)]
        k = np.r_[1.0, k + 1]
        a = np.r_[2.0, a + 0.5]
    return float(np.exp(p[:7]).sum())


def descriptor(bars, probability):
    if len(bars) != 97 or any(
        b.timestamp - a.timestamp != 3600 for a, b in zip(bars, bars[1:])
    ):
        raise ValueError("97 consecutive closed hours required")
    p = np.array([b.reference for b in bars])
    r = np.diff(np.log(p))
    vol = np.log1p([b.volume for b in bars])
    gap = np.log([b.pool / b.reference for b in bars])
    flow = np.array([b.signed_flow / max(1, b.volume) for b in bars[1:]])
    z = r / max(np.std(r[:48]), 1e-5)
    cusum = neg = 0
    for v in z[-48:]:
        cusum = max(0, cusum + v - 0.5)
        neg = max(0, neg - v - 0.5)
    # Equal-sized empirical distributions: exact one-dimensional Wasserstein-1.
    w = np.mean(abs(np.sort(z[:48]) - np.sort(z[48:])))
    increments = np.stack([r, np.diff(vol), flow, np.diff(gap)], axis=1)
    increments /= np.maximum(np.linalg.norm(increments, axis=0), 1e-8)
    second = (np.cumsum(increments, axis=0) - 0.5 * increments).T @ increments
    area = (second - second.T)[np.triu_indices(4, 1)] / 2
    v5 = float(np.sqrt(120 * np.mean(r[-72:] ** 2)))
    return np.r_[
        r[-72:].sum(),
        r[-24:].sum(),
        v5,
        probability,
        w,
        bocpd(z),
        max(cusum, neg),
        gap[-1],
        flow[-24:].mean(),
        vol[-24:].mean(),
        area,
    ]


class Manifold:
    """Train-only Mahalanobis kernel and out-of-sample diffusion coordinates."""

    def _weights(self, x):
        d = cdist(x, self.train, "mahalanobis", VI=self.precision)
        g = np.exp(-0.5 * (d / self.scale) ** 2)
        return d, g / np.maximum(g.sum(axis=1, keepdims=True), 1e-90)

    def coordinates(self, x):
        d, w = self._weights(x)
        emb = np.einsum("ij,jk->ik", w, self.phi)
        nearest = np.sort(np.maximum(d, 1e-8), axis=1)[:, 1:10]
        dim = 1 / np.maximum(
            0.05, np.log(nearest[:, -1, None] / nearest[:, :-1]).mean(axis=1)
        )
        cluster = self.clusters.predict(emb)
        return np.c_[x, emb, dim, np.eye(3)[cluster]]

    def fit(self, raw, returns):
        self.norm = StandardScaler().fit(raw)
        self.train = self.norm.transform(raw)
        self.precision = np.linalg.inv(
            np.cov(self.train.T) + 0.4 * np.eye(self.train.shape[1])
        )
        d = cdist(self.train, self.train, "mahalanobis", VI=self.precision)
        self.scale = max(0.1, np.median(d))
        g = np.exp(-0.5 * (d / self.scale) ** 2)
        deg = np.sqrt(g.sum(axis=1))
        eig, u = np.linalg.eigh(g / np.outer(deg, deg))
        self.phi = u[:, -4:-1] / deg[:, None] * len(g)
        self.clusters = KMeans(n_clusters=3, n_init=10, random_state=33).fit(
            self.phi * eig[-4:-1]
        )
        # Centered ridge with an unpenalized intercept. Keep the Gram reduction explicit.
        design = self.coordinates(self.train)
        self.center = design.mean(axis=0)
        self.offset = np.mean(returns)
        X = design - self.center
        gram = np.einsum("ij,ik->jk", X, X)
        self.beta = np.linalg.solve(
            gram + 35 * np.eye(X.shape[1]),
            np.einsum("ij,i->j", X, returns - self.offset),
        )
        if not np.isfinite(self.beta).all():
            raise ArithmeticError("non-finite ridge coefficients")
        return self

    def forecast(self, raw):
        x = self.coordinates(self.norm.transform([raw]))
        return (
            float(self.offset + np.dot(x[0] - self.center, self.beta)),
            int(x[0, -3:].argmax()),
            float(x[0, -4]),
        )


class Selector:
    """Disjoint linear arms. Update only the chosen arm after its trade expires."""

    def __init__(self, mode, seed=33):
        self.mode = mode
        self.rng = np.random.default_rng(seed)
        self.arms = {}
        self.last_end = 0

    def choose(self, t, x, offers):
        if self.last_end > t:
            raise ValueError("overlap")
        scores = {"reserve": 0.0}
        for name, (expected, loss) in sorted(offers.items()):
            if not np.isfinite([expected, loss]).all() or loss > 155 or expected <= 0:
                continue
            A, b = self.arms.setdefault(name, (4 * np.eye(len(x)), np.zeros(len(x))))
            inv = np.linalg.inv(A)
            mean = x @ inv @ b
            sigma = np.sqrt(x @ inv @ x)
            adj = {
                "fixed": 0.0,
                "ucb": mean + 2 * sigma,
                "thompson": mean + 2 * sigma * self.rng.normal(),
            }[self.mode]
            scores[name] = float(expected - 0.07 * loss + adj)
        return max(scores, key=scores.get), scores

    def settle(self, name, x, reward, forecast, end):
        if end <= self.last_end:
            raise ValueError("duplicate settlement")
        if name != "reserve":
            A, b = self.arms[name]
            A += np.outer(x, x)
            b += x * np.clip(reward - forecast, -60, 60)
        self.last_end = end

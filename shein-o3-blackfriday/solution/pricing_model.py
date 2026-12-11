#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""O3「赢在黑五」可复现定价模型。

需求侧采用两段式路由：
- 类目级模型用 price_test=2 的整类随机周估计类目总量价格系数 eta；
- SKU 级模型用 price_test=1 的单品随机调价估计份额竞争系数 beta 与自身弹性。
两类参数均按批次从历史重新估计，不读取 development_scenario.json。

仅使用当前数据目录中的 history.csv、promo_skus.csv、constraints.json 和 rules.py。
依赖：Python 3.10+、NumPy。输出：7000 行折扣 CSV 与模型诊断 JSON。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import heapq
import importlib.util
import itertools
import json
import math
import time
from pathlib import Path

import numpy as np

TIERS = np.array([0.0, 0.1, 0.2, 0.3, 0.5], dtype=float)
SAT_FROM = 0.30
SATURATION = 0.36
CATEGORY_BETA = 1.30
CATEGORY_ETA = 0.22
HEAT_RHO = 0.60
HEAT_SIGMA = 0.30
# 公开开发场景只用于确定全局先验；SKU 级参数始终从当前批历史重新估计。
# 大促弹性放大的形状（相对强度）。峰值由历史活动日估计，这里只保留加分曲线形状。
PROMO_SHAPE = np.array([1.05, 1.10, 1.15, 1.25, 1.40, 1.65, 2.20])
PROMO_RAMP = np.array([1.00, 1.02, 1.04, 1.09, 1.19, 1.43, 1.95])


def load_rules(data_dir: Path):
    """直接加载当前资料包的官方规则实现。"""
    path = data_dir / "rules.py"
    spec = importlib.util.spec_from_file_location("o3_official_rules", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"无法加载规则文件：{path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_csv(path: Path):
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_batch(data_dir: Path):
    rules = load_rules(data_dir)
    with (data_dir / "constraints.json").open(encoding="utf-8") as f:
        cons = json.load(f)
    rules.validate_constraints(cons)
    if list(cons["discount_tiers"]) != TIERS.tolist():
        raise ValueError("模型折扣档与 constraints.json 不一致")

    sku_rows = read_csv(data_dir / "promo_skus.csv")
    history_rows = read_csv(data_dir / "history.csv")
    sku_ids = [r["sku_id"] for r in sku_rows]
    if len(sku_ids) != len(set(sku_ids)):
        raise ValueError("promo_skus.csv 存在重复 SKU")
    dates = sorted({r["date"] for r in history_rows})
    si = {s: i for i, s in enumerate(sku_ids)}
    di = {d: i for i, d in enumerate(dates)}
    n, ndays = len(sku_ids), len(dates)
    if ndays < 30:
        raise ValueError("历史天数不足，无法稳定估计需求")

    shape = (n, ndays)
    price = np.zeros(shape)
    sales = np.zeros(shape)
    stock = np.zeros(shape)
    impressions = np.zeros(shape)
    cart = np.zeros(shape)
    price_test = np.zeros(shape, dtype=np.int8)
    seen = np.zeros(shape, dtype=bool)
    events = np.empty(ndays, dtype=object)
    categories = sorted({r["category"] for r in sku_rows})
    subcategories = sorted({r["sub_category"] for r in sku_rows})
    cat_map = {v: i for i, v in enumerate(categories)}
    sub_map = {v: i for i, v in enumerate(subcategories)}

    for r in history_rows:
        if r["sku_id"] not in si or r["date"] not in di:
            raise ValueError("history.csv 含未知 SKU 或日期")
        i, j = si[r["sku_id"]], di[r["date"]]
        if seen[i, j]:
            raise ValueError(f"历史记录重复：{r['sku_id']} {r['date']}")
        seen[i, j] = True
        price[i, j] = float(r["price"])
        sales[i, j] = float(r["sales"])
        stock[i, j] = float(r["stock_available"])
        impressions[i, j] = float(r["impressions"])
        cart[i, j] = float(r["add_to_cart"])
        price_test[i, j] = int(r["price_test"])
        event = r["site_event"]
        if events[j] is None:
            events[j] = event
        elif events[j] != event:
            raise ValueError(f"同一天站点状态不一致：{r['date']}")
    if not seen.all():
        raise ValueError("history.csv 不是完整的 SKU×日期面板")

    batch = {
        "rules": rules,
        "cons": cons,
        "sku_ids": sku_ids,
        "dates": dates,
        "p0": np.array([float(r["orig_price"]) for r in sku_rows]),
        "cost": np.array([float(r["cost"]) for r in sku_rows]),
        "stock": np.array([float(r["promo_stock"]) for r in sku_rows]),
        "cat": np.array([cat_map[r["category"]] for r in sku_rows], dtype=int),
        "sub": np.array([sub_map[r["sub_category"]] for r in sku_rows], dtype=int),
        "categories": categories,
        "subcategories": subcategories,
        "price": price,
        "sales": sales,
        "stock_hist": stock,
        "impressions": impressions,
        "cart": cart,
        "price_test": price_test,
        "events": events,
    }
    return batch


def saturated_log_price(log_ratio: np.ndarray) -> np.ndarray:
    """与公开需求内核一致：深折扣超过 sat_from 后边际响应递减。"""
    knot = math.log(1.0 - SAT_FROM)
    return np.where(log_ratio >= knot, log_ratio,
                    knot + SATURATION * (log_ratio - knot))


def category_statistics(log_ratio: np.ndarray, sub: np.ndarray, weights: np.ndarray,
                        beta: float, eta: float):
    """返回类目曝光竞争项，以及各类目的 D、lb 中间量。"""
    n_sub = int(sub.max()) + 1
    onehot = np.eye(n_sub)[sub].T
    d = onehot @ (weights[:, None] * np.exp(-beta * log_ratio))
    lb = onehot @ (weights[:, None] * log_ratio)
    d = np.maximum(d, 1e-12)
    factor = np.exp(-eta * lb[sub]) / d[sub]
    return factor, d, lb


def poisson_fe_slope(x: np.ndarray, y: np.ndarray, group: np.ndarray):
    """类目×日固定效应下的 Poisson 斜率，固定效应用解析剖面消除。

    模型：log E[y] = a_group + slope * x。给定斜率时 a_group 有闭式解，
    因此只需对一维得分函数做二分求根，无需构造数千个虚拟变量。
    """
    _, inverse = np.unique(group, return_inverse=True)
    n_group = int(inverse.max()) + 1
    y_sum = np.bincount(inverse, y, minlength=n_group)

    def score_profiled(slope):
        exp_term = np.bincount(inverse, np.exp(np.clip(slope * x, -50, 50)), minlength=n_group)
        intercept = np.log(np.maximum(y_sum, 1e-9) / np.maximum(exp_term, 1e-9))
        mu = np.exp(np.clip(intercept[inverse] + slope * x, -50, 50))
        return float(np.sum(x * (y - mu))), mu

    low, high = -6.0, 6.0
    for _ in range(80):
        mid = 0.5 * (low + high)
        if score_profiled(mid)[0] > 0:
            low = mid
        else:
            high = mid
    slope = 0.5 * (low + high)
    mu = score_profiled(slope)[1]
    info = float(np.sum(mu * x * x))
    stderr = math.sqrt(1.0 / info) if info > 0 else float("inf")
    return slope, stderr, int(inverse.size)


def estimate_share_beta(batch: dict, weights: np.ndarray) -> tuple[float, dict]:
    """SKU 级模型：用单品随机调价样本识别类目内份额竞争系数 beta。

    价格为随机时，同一类目同一天内的相对价格差异是外生的；曝光只反映份额
    分配、不含自身加购弹性，因此用它分离出纯竞争系数。
    """
    effective = saturated_log_price(np.log(batch["price"] / batch["p0"][:, None]))
    valid = ((batch["price_test"] == 1) & (batch["stock_hist"] > 0)
             & (batch["impressions"] > 0))
    ii, jj = np.nonzero(valid)
    if len(ii) < 500 or len(np.unique(batch["sub"][ii] * 1000 + jj)) < 100:
        return CATEGORY_BETA, {"beta_source": "fallback_default", "beta_rows": int(len(ii))}
    slope, stderr, nobs = poisson_fe_slope(-effective[ii, jj], batch["impressions"][ii, jj],
                                           batch["sub"][ii] * 1000 + jj)
    beta = float(np.clip(slope, 0.3, 4.0))
    return beta, {
        "beta_source": "estimated_from_price_test_1",
        "beta_rows": nobs,
        "beta_estimate_raw": float(slope),
        "beta_stderr": float(stderr),
    }


def estimate_category_eta(batch: dict, weights: np.ndarray) -> tuple[float, dict]:
    """类目级模型：用整类随机周识别类目总量价格系数 eta。

    整类同档折扣时类目内份额不变，只有类目总需求变化，因此可在
    “类目固定效应 + 日期固定效应”下用类目总曝光回归识别 eta。
    """
    n, ndays = batch["sales"].shape
    sub = batch["sub"]
    n_sub = int(sub.max()) + 1
    log_ratio = np.log(batch["price"] / batch["p0"][:, None])
    effective = saturated_log_price(log_ratio)
    test = batch["price_test"]

    in_test_day = np.zeros((n_sub, ndays), dtype=bool)
    for s in range(n_sub):
        rows = sub == s
        in_test_day[s] = (test[rows] == 2).mean(axis=0) > 0.5
    cat_idx, day_idx = np.nonzero(in_test_day)
    if len(cat_idx) < 60 or len(np.unique(cat_idx)) < 5:
        return CATEGORY_ETA, {"eta_source": "fallback_default", "eta_rows": int(len(cat_idx))}

    lb = np.zeros((n_sub, ndays))
    total_impressions = np.zeros((n_sub, ndays))
    for s in range(n_sub):
        rows = sub == s
        w = np.maximum(batch["impressions"][rows], 1e-9)
        lb[s] = (w * effective[rows]).sum(axis=0) / w.sum(axis=0)
        total_impressions[s] = batch["impressions"][rows].sum(axis=0)

    y = np.log(np.maximum(total_impressions[cat_idx, day_idx], 1.0))
    regressor = -lb[cat_idx, day_idx]

    def demean(values, group):
        counts = np.bincount(group, minlength=group.max() + 1)
        means = np.bincount(group, values, minlength=group.max() + 1) / np.maximum(counts, 1)
        return values - means[group]

    y_demeaned = demean(y, cat_idx)
    x_demeaned = demean(regressor, cat_idx)
    _, day_inverse = np.unique(day_idx, return_inverse=True)
    dummies = np.zeros((len(y), int(day_inverse.max()) + 1))
    dummies[np.arange(len(y)), day_inverse] = 1.0
    dummies = np.column_stack([demean(dummies[:, k], cat_idx) for k in range(dummies.shape[1])])
    design = np.column_stack([x_demeaned, dummies[:, 1:]])
    coef = np.linalg.lstsq(design, y_demeaned, rcond=None)[0]
    eta = float(np.clip(coef[0], 0.0, 1.5))
    return eta, {
        "eta_source": "estimated_from_price_test_2",
        "eta_category_days": int(len(cat_idx)),
        "eta_categories": int(len(np.unique(cat_idx))),
        "eta_estimate_raw": float(coef[0]),
    }


def poisson_fe_fit(x: np.ndarray, y: np.ndarray, group: np.ndarray, init, ridge: float = 1e-6):
    """多变量 Poisson 固定效应：剖面消除组截距后用牛顿法估计斜率系数。"""
    _, inverse = np.unique(group, return_inverse=True)
    n_group = int(inverse.max()) + 1
    y_sum = np.bincount(inverse, y, minlength=n_group)
    slopes = np.array(init, dtype=float)
    for _ in range(60):
        response = np.exp(np.clip(x @ slopes, -40, 40))
        expected = np.bincount(inverse, response, minlength=n_group)
        intercept = np.log(np.maximum(y_sum, 1e-9) / np.maximum(expected, 1e-9))
        mu = np.exp(np.clip(intercept[inverse] + x @ slopes, -40, 40))
        gradient = x.T @ (y - mu)
        hessian = (x * mu[:, None]).T @ x
        try:
            step = np.linalg.solve(hessian + np.eye(x.shape[1]) * ridge, gradient)
        except np.linalg.LinAlgError:
            break
        slopes += np.clip(step, -0.5, 0.5)
        if np.max(np.abs(step)) < 1e-8:
            break
    return slopes


def estimate_promo_multipliers(batch: dict, beta: float) -> tuple[np.ndarray | None, dict]:
    """用历史站点活动日/预热日估计大促弹性放大倍数，再按先验形状生成七天曲线。

    自身价格系数 = beta + e * m；活动日与常规日的系数差除以常规自身弹性，
    即得到活动日的放大倍数 m。峰值以活动日倍数为准，形状沿用先验曲线。
    """
    p0 = batch["p0"][:, None]
    x = -saturated_log_price(np.log(batch["price"] / p0))
    valid = (batch["price_test"] == 1) & (batch["stock_hist"] > 0)
    ii, jj = np.nonzero(valid)
    is_event = batch["events"][jj] == "event"
    is_warmup = batch["events"][jj] == "warmup"
    n_regular = int(np.sum(~is_event & ~is_warmup))
    n_event, n_warmup = int(is_event.sum()), int(is_warmup.sum())
    if n_event < 200 or n_regular < 1000:
        return None, {"promo_source": "fallback_insufficient_event_rows", "promo_event_rows": n_event}

    features = np.column_stack([x[ii, jj], x[ii, jj] * is_event, x[ii, jj] * is_warmup])
    coef = poisson_fe_fit(features, batch["cart"][ii, jj], batch["sub"][ii] * 1000 + jj,
                          [1.8, 0.3, 0.1])
    own_regular = float(coef[0])
    own_event = float(coef[0] + coef[1])
    own_warmup = float(coef[0] + coef[2])
    elasticity = own_regular - beta
    if elasticity <= 0.25:
        return None, {"promo_source": "fallback_unstable_denominator",
                      "promo_own_elasticity": elasticity}

    m_event = (own_event - beta) / elasticity
    m_warmup = (own_warmup - beta) / elasticity
    if not np.isfinite(m_event) or m_event < 1.0:
        return None, {"promo_source": "fallback_implausible_multiplier", "promo_event_m_raw": float(m_event)}

    m_peak = float(np.clip(m_event, 1.0, 3.0))
    weight = (PROMO_SHAPE - 1.0) / (PROMO_SHAPE.max() - 1.0)
    ramp = 1.0 + (m_peak - 1.0) * weight
    return ramp, {
        "promo_source": "estimated_from_site_events",
        "promo_event_rows": n_event,
        "promo_warmup_rows": n_warmup,
        "promo_regular_rows": n_regular,
        "promo_own_regular": own_regular,
        "promo_m_event": float(m_event),
        "promo_m_warmup": float(m_warmup),
        "promo_ramp": ramp.tolist(),
    }


def solve_ridge(design: np.ndarray, target: np.ndarray, ridge: float = 1.0):
    penalty = np.eye(design.shape[1]) * ridge
    penalty[0, 0] = 1e-8
    return np.linalg.solve(design.T @ design + penalty, design.T @ target)


def forecast_date_effects(delta: np.ndarray, dates: list[str], events: np.ndarray,
                          promo_dates: list[str]) -> tuple[np.ndarray, dict]:
    """用趋势、星期和站点状态解释历史日效应，再外推大促七天。"""
    ndays = len(dates)
    hist_dt = [dt.date.fromisoformat(d) for d in dates]
    promo_dt = [dt.date.fromisoformat(d) for d in promo_dates]
    event = (events == "event").astype(float)
    warmup = (events == "warmup").astype(float)
    time_x = np.arange(ndays) / max(1, ndays - 1)

    def design(datetimes, time_values, event_values, warmup_values):
        cols = [np.ones(len(datetimes)), time_values]
        for weekday in range(1, 7):
            cols.append(np.array([d.weekday() == weekday for d in datetimes], dtype=float))
        cols.extend([event_values, warmup_values])
        return np.column_stack(cols)

    x_hist = design(hist_dt, time_x, event, warmup)
    coef = solve_ridge(x_hist, np.log(np.maximum(delta, 1e-8)), ridge=2.0)
    future_time = (ndays + np.arange(7)) / max(1, ndays - 1)
    x_future = design(promo_dt, future_time, np.ones(7), np.zeros(7))
    future = np.exp(x_future @ coef) * PROMO_RAMP
    diagnostics = {
        "trend_coefficient": float(coef[1]),
        "event_log_lift": float(coef[-2]),
        "warmup_log_lift": float(coef[-1]),
        "future_date_effects": future.tolist(),
    }
    return future, diagnostics


def estimate_demand(batch: dict, demand_scale: float, competition_beta: float, category_eta: float,
                    promo_m: np.ndarray, robust_k: float = 1.0, min_info: float = 3.0,
                    min_rows: int = 8):
    """随机实验 Poisson 固定效应模型 + 收缩的 SKU 价格响应。"""
    p0 = batch["p0"][:, None]
    log_ratio = np.log(batch["price"] / p0)
    effective = saturated_log_price(log_ratio)
    x = -effective
    sub = batch["sub"]

    # 曝光的历史均值近似类目内商品权重；只用当前批数据。
    popularity = batch["impressions"][:, -28:].mean(axis=1) + 1.0
    weights = popularity / np.maximum(np.bincount(sub, popularity), 1e-12)[sub]
    category_factor, _, _ = category_statistics(effective, sub, weights,
                                                competition_beta, category_eta)

    valid = ((batch["price_test"] == 1) & (batch["stock_hist"] > 0)
             & (batch["sales"] < batch["stock_hist"]))
    ii, jj = np.nonzero(valid)
    if len(ii) < 1000:
        raise ValueError("单品随机调价样本不足")
    y = batch["sales"][ii, jj]
    xx = x[ii, jj]
    event = (batch["events"][jj] == "event").astype(float)
    warmup = (batch["events"][jj] == "warmup").astype(float)
    time_centered = jj / max(1, batch["price"].shape[1] - 1) - 0.5
    features = np.column_stack([xx, xx * event, xx * warmup, xx * time_centered])
    log_category = np.log(np.maximum(category_factor[ii, jj], 1e-12))

    n, ndays = batch["sales"].shape
    alpha = np.maximum(np.bincount(ii, y, minlength=n) + 0.1, 0.1)
    alpha /= np.maximum(np.bincount(ii, minlength=n), 1)
    delta = np.ones(ndays)
    beta = np.array([1.5, 0.1, 0.0, 0.0])

    for _ in range(24):
        response = np.exp(np.clip(features @ beta, -8, 8))
        exposure = delta[jj] * category_factor[ii, jj] * response
        alpha = (np.bincount(ii, y, minlength=n) + 0.05) / np.maximum(
            np.bincount(ii, exposure, minlength=n) + 0.01, 1e-9)
        exposure = alpha[ii] * category_factor[ii, jj] * response
        delta = (np.bincount(jj, y, minlength=ndays) + 0.05) / np.maximum(
            np.bincount(jj, exposure, minlength=ndays) + 0.01, 1e-9)
        norm = math.exp(float(np.mean(np.log(np.maximum(delta, 1e-12)))))
        delta /= norm
        alpha *= norm

        mu = np.maximum(alpha[ii] * delta[jj] * category_factor[ii, jj] * response, 1e-9)
        gradient = features.T @ (y - mu)
        hessian = (features * mu[:, None]).T @ features
        ridge = np.diag([0.2, 5.0, 5.0, 5.0])
        try:
            step = np.linalg.solve(hessian + ridge, gradient - ridge @ beta)
        except np.linalg.LinAlgError:
            break
        step = np.clip(step, -0.5, 0.5)
        beta += step
        beta[0] = np.clip(beta[0], 0.2, 6.0)
        beta[1:] = np.clip(beta[1:], -3.0, 3.0)
        if np.max(np.abs(step)) < 1e-5:
            break

    # SKU 斜率做经验贝叶斯式收缩，避免单品小样本过拟合。
    mu = np.maximum(alpha[ii] * delta[jj] * category_factor[ii, jj]
                    * np.exp(np.clip(features @ beta, -8, 8)), 1e-9)
    score = np.bincount(ii, (y - mu) * xx, minlength=n)
    information = np.bincount(ii, mu * xx * xx, minlength=n)
    counts = np.bincount(ii, minlength=n)
    raw_slope = np.clip(beta[0] + score / (information + 12.0), 0.30, 6.0)

    # 策略 1：用后验标准差取下界，抑制小样本把弹性估高。
    dispersion = float(np.sum((y - mu) ** 2 / np.maximum(mu, 1e-9)) / max(1, len(y) - ndays))
    dispersion = float(np.clip(dispersion, 1.0, 8.0))
    slope_se = np.sqrt(dispersion / (information + 12.0))
    slope = np.clip(raw_slope - robust_k * slope_se, 0.30, 6.0)

    # 策略 2：随机样本过少的 SKU 不做个性化定价，固定为不打折。
    active = (counts >= min_rows) & (information >= min_info)

    # 用 SKU 斜率重新校准固定效应。
    for _ in range(12):
        response = np.exp(np.clip(slope[ii] * xx + features[:, 1:] @ beta[1:], -8, 8))
        exposure = delta[jj] * category_factor[ii, jj] * response
        alpha = (np.bincount(ii, y, minlength=n) + 0.05) / np.maximum(
            np.bincount(ii, exposure, minlength=n) + 0.01, 1e-9)
        exposure = alpha[ii] * category_factor[ii, jj] * response
        delta = (np.bincount(jj, y, minlength=ndays) + 0.05) / np.maximum(
            np.bincount(jj, exposure, minlength=ndays) + 0.01, 1e-9)
        norm = math.exp(float(np.mean(np.log(np.maximum(delta, 1e-12)))))
        delta /= norm
        alpha *= norm

    future_delta, date_diag = forecast_date_effects(
        delta, batch["dates"], batch["events"], batch["cons"]["promo_dates"])

    # 最近三周的残差估计持续热度，并按 AR(1) 强度向大促衰减。
    recent = jj >= ndays - min(21, ndays)
    mu = np.maximum(alpha[ii] * delta[jj] * category_factor[ii, jj]
                    * np.exp(np.clip(slope[ii] * xx + features[:, 1:] @ beta[1:], -8, 8)), 1e-9)
    obs = np.bincount(ii[recent], y[recent], minlength=n)
    expected = np.bincount(ii[recent], mu[recent], minlength=n)
    shrink = expected / (expected + 20.0)
    heat = np.clip(0.5 * shrink * np.log((obs + 1.0) / (expected + 1.0)), -0.8, 0.8)

    t = np.arange(1, 8, dtype=float)
    heat_factor = np.exp(heat[:, None] * HEAT_RHO ** t[None, :]
                         + 0.5 * HEAT_SIGMA ** 2 * (1.0 - HEAT_RHO ** (2 * t))[None, :])
    base = alpha[:, None] * future_delta[None, :] * heat_factor * demand_scale
    elasticity = np.maximum(0.05, slope - competition_beta)
    gamma = competition_beta + elasticity[:, None] * promo_m[None, :]
    diagnostics = {
        "randomized_rows": int(len(y)),
        "global_price_coefficients": beta.tolist(),
        "category_beta": float(competition_beta),
        "category_eta": float(category_eta),
        "slope_robust_k": float(robust_k),
        "slope_dispersion": dispersion,
        "slope_se_median": float(np.median(slope_se)),
        "abstained_skus": int(np.sum(~active)),
        "active_sku_share": float(np.mean(active)),
        "raw_slope_percentiles": np.percentile(raw_slope, [0, 10, 50, 90, 100]).tolist(),
        "sku_slope_percentiles": np.percentile(slope, [0, 10, 50, 90, 100]).tolist(),
        "base_demand_percentiles": np.percentile(base, [0, 10, 50, 90, 100]).tolist(),
        "heat_percentiles": np.percentile(heat, [0, 10, 50, 90, 100]).tolist(),
        **date_diag,
    }
    return base, gamma, weights, active, diagnostics


def expected_capped_sales(lam: np.ndarray, left: np.ndarray):
    """正态近似的 E[min(Poisson(lam), left)]，并限制在可行范围内。"""
    lam = np.maximum(lam, 0.0)
    left = np.maximum(left, 0.0)
    sigma = np.sqrt(np.maximum(lam, 1e-8))
    z = np.clip((left - lam) / sigma, -8.0, 8.0)
    # tanh 近似标准正态 CDF，避免引入 SciPy 依赖。
    cdf = 0.5 * (1.0 + np.tanh(0.7978845608 * (z + 0.044715 * z ** 3)))
    pdf = np.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
    result = lam - sigma * pdf - (lam - left) * cdf
    return np.clip(result, 0.0, np.minimum(lam, left))


def all_patterns():
    """枚举七天内不反向收紧的折扣序列，含全部固定档。"""
    return np.array(list(itertools.combinations_with_replacement(range(5), 7)), dtype=np.int8)


def build_candidates(batch, base, gamma, weights, patterns, q, beta, eta, active=None,
                     abstain_tier: int = 0):
    """在当前类目竞争环境下，计算每个 SKU 的全部候选序列。"""
    n = len(batch["sku_ids"])
    p0, stock, sub = batch["p0"], batch["stock"], batch["sub"]
    prices = np.array([[batch["rules"].price_of(float(p), float(d)) for d in TIERS] for p in p0])
    feasible = np.array([[batch["rules"].margin_ok(float(p), float(c), float(d)) for d in TIERS]
                         for p, c in zip(p0, batch["cost"])])
    ell = np.log(prices / p0[:, None])
    effective = saturated_log_price(ell)
    current_ell = np.take_along_axis(effective, q, axis=1)
    _, d_all, lb_all = category_statistics(current_ell, sub, weights, beta, eta)
    candidates = []

    abstain_index = int(np.nonzero((patterns == abstain_tier).all(axis=1))[0][0])
    for i in range(n):
        pat = patterns[feasible[i][patterns].all(axis=1)]
        if active is not None and not active[i] and feasible[i][abstain_tier]:
            pat = patterns[[abstain_index]]
        cand_ell = effective[i][pat]
        cand_price = prices[i][pat]
        d0 = d_all[sub[i]] - weights[i] * np.exp(-beta * current_ell[i])
        lb0 = lb_all[sub[i]] - weights[i] * current_ell[i]
        d_new = np.maximum(d0[None, :] + weights[i] * np.exp(-beta * cand_ell), 1e-12)
        lb_new = lb0[None, :] + weights[i] * cand_ell
        category = np.exp(-eta * lb_new) / d_new
        lam = base[i][None, :] * np.exp(-gamma[i][None, :] * cand_ell) * category

        units = np.zeros_like(lam)
        left = np.full(len(pat), stock[i], dtype=float)
        for day in range(7):
            units[:, day] = expected_capped_sales(lam[:, day], left)
            left = np.maximum(0.0, left - units[:, day])
        gmv = np.sum(units * cand_price, axis=1)
        subsidy = np.sum(units * (p0[i] - cand_price), axis=1)
        candidates.append({"patterns": pat, "units": units, "gmv": gmv, "subsidy": subsidy})
    return candidates


def select_at_shadow_price(candidates, shadow):
    indices = np.array([int(np.argmax(c["gmv"] - shadow * c["subsidy"])) for c in candidates])
    gmv = float(sum(c["gmv"][j] for c, j in zip(candidates, indices)))
    subsidy = float(sum(c["subsidy"][j] for c, j in zip(candidates, indices)))
    return indices, gmv, subsidy


def fill_remaining_budget(candidates, indices, gmv, subsidy, target):
    """在离散拉格朗日解之后，用剩余预算做可行的边际 GMV 升级。"""
    versions = np.zeros(len(candidates), dtype=int)
    heap = []

    def best_upgrade(i, remaining):
        c = candidates[i]
        current = indices[i]
        delta_sub = c["subsidy"] - c["subsidy"][current]
        delta_gmv = c["gmv"] - c["gmv"][current]
        ok = (delta_sub > 1e-8) & (delta_sub <= remaining + 1e-8) & (delta_gmv > 1e-8)
        if not ok.any():
            return None
        ratios = np.where(ok, delta_gmv / np.maximum(delta_sub, 1e-12), -np.inf)
        j = int(np.argmax(ratios))
        return float(ratios[j]), j, float(delta_sub[j]), float(delta_gmv[j])

    remaining = max(0.0, target - subsidy)
    for i in range(len(candidates)):
        item = best_upgrade(i, remaining)
        if item:
            ratio, j, ds, dg = item
            heapq.heappush(heap, (-ratio, i, j, ds, dg, int(versions[i])))

    while heap:
        neg_ratio, i, j, ds, dg, version = heapq.heappop(heap)
        if version != versions[i]:
            continue
        remaining = target - subsidy
        if ds > remaining + 1e-7:
            item = best_upgrade(i, remaining)
            if item:
                ratio, nj, nds, ndg = item
                heapq.heappush(heap, (-ratio, i, nj, nds, ndg, int(versions[i])))
            continue
        indices[i] = j
        versions[i] += 1
        subsidy += ds
        gmv += dg
        remaining = target - subsidy
        item = best_upgrade(i, remaining)
        if item:
            ratio, nj, nds, ndg = item
            heapq.heappush(heap, (-ratio, i, nj, nds, ndg, int(versions[i])))
    return indices, gmv, subsidy


def optimize(batch, base, gamma, weights, target, beta, eta, outer_iterations=2, active=None,
             abstain_tier: int = 0):
    patterns = all_patterns()
    n = len(batch["sku_ids"])
    q = np.zeros((n, 7), dtype=np.int8)
    best = None
    for _ in range(outer_iterations):
        candidates = build_candidates(batch, base, gamma, weights, patterns, q, beta, eta, active,
                                      abstain_tier)
        feasible_best = None
        low, high = 0.0, 1.0
        for _ in range(60):
            indices, gmv, subsidy = select_at_shadow_price(candidates, high)
            if subsidy <= target:
                break
            high *= 2.0
        for _ in range(28):
            mid = (low + high) / 2.0
            indices, gmv, subsidy = select_at_shadow_price(candidates, mid)
            if subsidy > target:
                low = mid
            else:
                if feasible_best is None or gmv > feasible_best[1]:
                    feasible_best = (indices.copy(), gmv, subsidy)
                high = mid
        if feasible_best is None:
            raise ValueError("无法找到满足内部预算目标的方案")
        indices, gmv, subsidy = fill_remaining_budget(candidates, *feasible_best, target)
        q = np.array([c["patterns"][j] for c, j in zip(candidates, indices)], dtype=np.int8)
        best = (q, candidates, indices, gmv, subsidy)
    return best


def write_submission(batch, result, output: Path):
    q, candidates, indices, _, _ = result
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["sku_id", "date", "discount"])
        for i, sku_id in enumerate(batch["sku_ids"]):
            for day, date in enumerate(batch["cons"]["promo_dates"]):
                writer.writerow([sku_id, date, f"{TIERS[q[i, day]]:.1f}"])


def validate_submission(batch, output: Path):
    rules = batch["rules"]
    skus = [dict(sku_id=s, P0=float(p), cost=float(c))
            for s, p, c in zip(batch["sku_ids"], batch["p0"], batch["cost"])]
    tiers, issues, n_bad, zero = rules.read_submission(
        output, skus, batch["cons"]["promo_dates"], reject_unknown_batch=True)
    if n_bad or zero:
        raise ValueError(f"输出自检失败：issues={issues}, 毛利不足SKU={len(zero)}")
    if sum(len(v) for v in tiers.values()) != 7000:
        raise ValueError("输出不是 7000 个 SKU·日格子")


def locate_package(root: Path, name: str):
    """在常见位置查找数据包，便于在他人机器上直接运行。"""
    candidates = [
        root / "O3" / "O3_赢在黑五_资料包" / name,
        Path.cwd() / name,
        Path.cwd() / "O3" / "O3_赢在黑五_资料包" / name,
        root / name,
        root.parent / name,
    ]
    for c in candidates:
        if (c / "promo_skus.csv").is_file() and (c / "history.csv").is_file():
            return c
    for base in (Path.cwd(), root):
        try:
            for p in sorted(base.glob("**/" + name)):
                if (p / "promo_skus.csv").is_file():
                    return p
        except (OSError, ValueError):
            continue
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="开发自测包或正式盲评包目录；默认自动查找，优先正式盲评包")
    parser.add_argument("--out", type=Path, default=None,
                        help="输出定价 CSV；默认写入当前工作目录")
    parser.add_argument("--report", type=Path, help="输出模型诊断 JSON")
    parser.add_argument("--budget-utilization", type=float, default=0.90,
                        help="内部预算目标占名义预算比例，默认 0.90；不使用 2000 容差")
    parser.add_argument("--demand-scale", type=float, default=1.0, help="整体需求校准系数，默认 1.0")
    parser.add_argument("--outer-iterations", type=int, default=2, help="类目竞争外层迭代次数，默认 2")
    parser.add_argument("--beta", type=float, help="覆盖份额竞争系数，默认由 price_test=1 估计")
    parser.add_argument("--eta", type=float, help="覆盖类目总量系数，默认由 price_test=2 估计")
    parser.add_argument("--promo-mode", choices=("prior", "estimated"), default="prior",
                        help="大促弹性放大曲线：prior 用先验形状（默认，实测更稳）；"
                             "estimated 用历史活动日估计")
    parser.add_argument("--slope-robust-k", type=float, default=0.75,
                        help="弹性下界强度，用于 slope − k·se，默认 0.75；0 表示关闭")
    parser.add_argument("--min-sku-info", type=float, default=0.0,
                        help="低于该信息量视为小样本，不做个性化定价；默认 0 即关闭")
    parser.add_argument("--min-sku-rows", type=int, default=0,
                        help="随机样本行数低于该值视为小样本；默认 0 即关闭")
    parser.add_argument("--abstain-tier", type=int, default=2,
                        help="小样本 SKU 的回退折扣档位下标（2 表示 8 折），默认 2")
    args = parser.parse_args()
    if not 0 < args.budget_utilization <= 1.0:
        raise ValueError("budget-utilization 必须在 (0,1] 内")
    if not math.isfinite(args.demand_scale) or args.demand_scale <= 0:
        raise ValueError("demand-scale 必须为正数")

    root = Path(__file__).resolve().parent.parent
    if args.data_dir is None:
        found = locate_package(root, "正式盲评包") or locate_package(root, "开发自测包")
        if found is None:
            raise SystemExit(
                "未找到数据包。请用 --data-dir 指向解压后的目录，例如：\n"
                "  python pricing_model.py --data-dir ./正式盲评包 --out ./formal_pricing.csv")
        args.data_dir = found
    for required in ("promo_skus.csv", "history.csv", "constraints.json", "rules.py"):
        if not (args.data_dir / required).is_file():
            raise SystemExit(f"目录 {args.data_dir} 缺少 {required}，请确认指向解压后的数据包目录")
    if args.out is None:
        name = "formal_pricing.csv" if args.data_dir.name == "正式盲评包" else "development_pricing.csv"
        args.out = Path.cwd() / name
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)

    started = time.time()
    batch = load_batch(args.data_dir)

    sub = batch["sub"]
    popularity = batch["impressions"][:, -28:].mean(axis=1) + 1.0
    weights = popularity / np.maximum(np.bincount(sub, popularity), 1e-12)[sub]
    beta_hat, beta_diag = estimate_share_beta(batch, weights)
    eta_hat, eta_diag = estimate_category_eta(batch, weights)
    beta = float(args.beta) if args.beta is not None else beta_hat
    eta = float(args.eta) if args.eta is not None else eta_hat
    if args.promo_mode == "estimated":
        promo_ramp, promo_diag = estimate_promo_multipliers(batch, beta)
        promo_m = PROMO_SHAPE if promo_ramp is None else promo_ramp
    else:
        promo_m = PROMO_SHAPE
        promo_diag = {"promo_source": "prior_shape_default"}

    base, gamma, weights, active, demand_diag = estimate_demand(
        batch, args.demand_scale, beta, eta, promo_m,
        robust_k=args.slope_robust_k, min_info=args.min_sku_info, min_rows=args.min_sku_rows)
    target = float(batch["cons"]["subsidy_budget"]) * args.budget_utilization
    result = optimize(batch, base, gamma, weights, target, beta, eta, args.outer_iterations,
                      active, args.abstain_tier)
    q, _, _, gmv, subsidy = result
    write_submission(batch, result, args.out)
    validate_submission(batch, args.out)

    prices = np.array([[batch["rules"].price_of(float(p), float(d)) for d in TIERS] for p in batch["p0"]])
    chosen_price = np.take_along_axis(prices, q, axis=1)
    upper_bound = float(np.sum(batch["stock"] * np.max(batch["p0"][:, None] - chosen_price, axis=1)))
    report = {
        "mode": "model_estimate_not_official_score",
        "data_dir": str(args.data_dir.resolve()),
        "output": str(args.out.resolve()),
        "numpy_version": np.__version__,
        "discount_counts": {str(TIERS[k]): int(np.sum(q == k)) for k in range(5)},
        "nominal_budget": float(batch["cons"]["subsidy_budget"]),
        "internal_budget_target": target,
        "estimated_gmv": gmv,
        "estimated_subsidy": subsidy,
        "stock_subsidy_upper_bound": upper_bound,
        "demand_scale": args.demand_scale,
        "budget_utilization": args.budget_utilization,
        "category_models": {**beta_diag, **eta_diag, **promo_diag,
                            "beta_used": beta, "eta_used": eta},
        "demand_diagnostics": demand_diag,
        "elapsed_seconds": time.time() - started,
        "submission_sha256": hashlib.sha256(args.out.read_bytes()).hexdigest(),
    }
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in (
        "nominal_budget", "internal_budget_target", "estimated_gmv", "estimated_subsidy",
        "stock_subsidy_upper_bound", "discount_counts", "category_models", "elapsed_seconds")},
        ensure_ascii=False, indent=2))
    print(f"已生成并通过官方 rules.py 格式/毛利自检：{args.out}")
    print("以上为模型估计，不是官方正式分数；正式预算仍须由主办方盲评确认。")


if __name__ == "__main__":
    main()

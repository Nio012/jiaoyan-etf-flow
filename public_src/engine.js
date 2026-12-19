/**
 * 椒盐研究 · ETF 申赎纯前端量化计算引擎（与 backend/analytics.py 严格同口径）
 * 支持静态公开部署（Cloudflare Pages / Vercel / GitHub Pages），零后端依赖。
 */
(function (global) {
  "use strict";

  function roundVal(v, digits = 2) {
    if (v === null || v === undefined || !Number.isFinite(v)) return null;
    const p = Math.pow(10, digits);
    return Math.round(v * p) / p;
  }

  function ffillArray(arr) {
    const out = arr.slice();
    let last = null;
    for (let i = 0; i < out.length; i++) {
      if (out[i] !== null && out[i] !== undefined) {
        last = out[i];
      } else if (last !== null) {
        out[i] = last;
      }
    }
    return out;
  }

  function ffillBfill(arr) {
    const out = ffillArray(arr);
    let next = null;
    for (let i = out.length - 1; i >= 0; i--) {
      if (out[i] !== null && out[i] !== undefined) {
        next = out[i];
      } else if (next !== null) {
        out[i] = next;
      }
    }
    return out;
  }

  function pearsonCorr(xs, ys) {
    const n = xs.length;
    if (n < 2) return null;
    let sx = 0, sy = 0;
    for (let i = 0; i < n; i++) { sx += xs[i]; sy += ys[i]; }
    const mx = sx / n, my = sy / n;
    let num = 0, dx2 = 0, dy2 = 0;
    for (let i = 0; i < n; i++) {
      const dx = xs[i] - mx;
      const dy = ys[i] - my;
      num += dx * dy;
      dx2 += dx * dx;
      dy2 += dy * dy;
    }
    if (dx2 < 1e-12 || dy2 < 1e-12) return null;
    return num / Math.sqrt(dx2 * dy2);
  }

  function linearRegression(xs, ys) {
    const n = xs.length;
    if (n < 2) return null;
    let sx = 0, sy = 0;
    for (let i = 0; i < n; i++) { sx += xs[i]; sy += ys[i]; }
    const mx = sx / n, my = sy / n;
    let num = 0, den = 0;
    for (let i = 0; i < n; i++) {
      const dx = xs[i] - mx;
      num += dx * (ys[i] - my);
      den += dx * dx;
    }
    if (den < 1e-12) return null;
    const slope = num / den;
    const intercept = my - slope * mx;
    return { slope, intercept };
  }

  function analyzeEtfFlow(bundle, opts) {
    const {
      codes = [],
      start_date = null,
      end_date = null,
      benchmark = "sh000300",
      flow_window = 20,
      fwd_window = 20,
    } = opts || {};

    const cleanCodes = Array.from(new Set(codes.map(c => String(c).trim()).filter(Boolean))).sort();
    if (cleanCodes.length === 0) throw new Error("请至少选择 1 只 ETF");

    const allDates = bundle.dates || [];
    const nAll = allDates.length;
    if (nAll < 2) throw new Error("数据包交易日不足");

    const metaMap = {};
    (bundle.catalog?.etfs || []).forEach(e => { metaMap[e.code] = e; });

    const effStart = start_date || allDates[0];
    const effEnd = end_date || allDates[nAll - 1];

    // 确定区间下标 [iStart, iEnd]
    let iStart = 0;
    while (iStart < nAll && allDates[iStart] < effStart) iStart++;
    let iEnd = nAll - 1;
    while (iEnd >= 0 && allDates[iEnd] > effEnd) iEnd--;
    if (iEnd - iStart + 1 < 2) throw new Error("有效交易日不足 2 天，请扩大时间区间");

    const qStart = iStart > 0 ? iStart - 1 : iStart;
    const hasPrev = qStart < iStart;

    // 过滤有效 ETF（区间内至少有 2 条原始记录）
    const warnings = [];
    const validCodes = [];
    for (const code of cleanCodes) {
      const rec = bundle.etfs[code];
      let cnt = 0;
      if (rec && rec.s && rec.n) {
        for (let i = qStart; i <= iEnd; i++) {
          if (rec.s[i] !== null && rec.n[i] !== null) cnt++;
        }
      }
      if (cnt < 2) {
        const m = metaMap[code] || {};
        warnings.push(
          `${code} ${m.name || code}（${m.exchange || ""}）在所选区间仅有 ${cnt} 条份额记录，已从日频申赎汇总中剔除（深市历史日频需配置 TUSHARE_TOKEN 或每日增量累积）。`
        );
      } else {
        validCodes.push(code);
      }
    }
    if (validCodes.length === 0) {
      throw new Error("所选 ETF 均缺少连续日频份额数据：" + warnings.join("；"));
    }

    const nDays = iEnd - iStart + 1;
    const dates = allDates.slice(iStart, iEnd + 1);

    // 逐只前向填充并汇总组合日频
    const sAum = new Float64Array(nDays);
    const sPrevAum = new Float64Array(nDays);
    const sShares = new Float64Array(nDays);
    const sFlow = new Float64Array(nDays);
    const sPnl = new Float64Array(nDays);

    const perEtfStats = [];

    for (const code of validCodes) {
      const rec = bundle.etfs[code];
      const shFull = ffillArray(rec.s.slice(qStart, iEnd + 1));
      const nvFull = ffillArray(rec.n.slice(qStart, iEnd + 1));
      const len = shFull.length;
      const aumFull = new Array(len).fill(null);
      for (let j = 0; j < len; j++) {
        if (shFull[j] !== null && nvFull[j] !== null) {
          aumFull[j] = shFull[j] * nvFull[j];
        }
      }

      const offset = hasPrev ? 1 : 0;
      let cumFlowCode = 0;
      let latestDayFlowCode = 0;
      let shStart = null, shEnd = null, nvStart = null, nvEnd = null, aumEnd = null;

      for (let t = 0; t < nDays; t++) {
        const j = t + offset;
        const sh = shFull[j];
        const nv = nvFull[j];
        const aum = aumFull[j];
        if (sh !== null) {
          if (shStart === null) shStart = sh;
          shEnd = sh;
          sShares[t] += sh;
        }
        if (nv !== null) {
          if (nvStart === null) nvStart = nv;
          nvEnd = nv;
        }
        if (aum !== null) {
          aumEnd = aum;
          sAum[t] += aum;
        }
        if (j > 0 && sh !== null && nv !== null && shFull[j - 1] !== null && aumFull[j - 1] !== null) {
          const prevA = aumFull[j - 1];
          const flow = (sh - shFull[j - 1]) * nv;
          const pnl = aum - prevA - flow;
          sPrevAum[t] += prevA;
          sFlow[t] += flow;
          sPnl[t] += pnl;
          cumFlowCode += flow;
          if (t === nDays - 1) latestDayFlowCode = flow;
        } else if (t === 0 && !hasPrev && aum !== null) {
          sPrevAum[t] += aum;
        }
      }

      const m = metaMap[code] || {};
      perEtfStats.push({
        code,
        name: m.name || code,
        category: m.category || "",
        sub_category: m.sub_category || "",
        nt_group: m.nt_group || "",
        is_nt: Boolean(m.is_nt),
        latest_nav: roundVal(nvEnd, 4),
        latest_shares_yi: roundVal(shEnd, 2),
        latest_aum: roundVal(aumEnd, 2),
        cum_net_flow: roundVal(cumFlowCode, 2),
        latest_day_flow: roundVal(latestDayFlowCode, 2),
        share_chg_pct: roundVal(shStart > 0 ? ((shEnd - shStart) / shStart) * 100 : 0, 2),
        nav_ret_pct: roundVal(nvStart > 0 ? ((nvEnd - nvStart) / nvStart) * 100 : 0, 2),
      });
    }

    if (!hasPrev) {
      sFlow[0] = 0;
      sPnl[0] = 0;
      sPrevAum[0] = sAum[0];
    }

    perEtfStats.sort((a, b) => Math.abs(b.cum_net_flow || 0) - Math.abs(a.cum_net_flow || 0));

    // 累计净申赎 & 累计涨跌贡献 & TWR & 模拟规模
    const cumFlow = new Float64Array(nDays);
    const cumPnl = new Float64Array(nDays);
    const twrCurve = new Float64Array(nDays);
    const simAum = new Float64Array(nDays);
    const startAum = sPrevAum[0] > 0 ? sPrevAum[0] : sAum[0];

    let accF = 0, accP = 0, twrFactor = 1.0;
    for (let t = 0; t < nDays; t++) {
      accF += sFlow[t];
      accP += sPnl[t];
      cumFlow[t] = accF;
      cumPnl[t] = accP;
      const r = (t === 0 && !hasPrev) ? 0 : (sPrevAum[t] > 0 ? sPnl[t] / sPrevAum[t] : 0);
      twrFactor *= (1.0 + r);
      twrCurve[t] = twrFactor - 1.0;
      simAum[t] = startAum * twrFactor;
    }

    // MWR (Modified Dietz)
    const mwrCurve = new Float64Array(nDays);
    const behaviorGap = new Float64Array(nDays);
    let sumAumRunning = 0;
    for (let t = 0; t < nDays; t++) {
      sumAumRunning += sAum[t];
      if (t === 0) {
        const denom = startAum > 0 ? startAum : sAum[0];
        mwrCurve[0] = denom > 0 ? cumPnl[0] / denom : 0;
      } else {
        let weightedFlow = 0;
        for (let k = 0; k <= t; k++) {
          weightedFlow += ((t - k + 0.5) / (t + 1.0)) * sFlow[k];
        }
        const avgCap = startAum + weightedFlow;
        const meanAum = sumAumRunning / (t + 1);
        const minFloor = Math.max(startAum * 0.25, meanAum * 0.5, 1e-6);
        mwrCurve[t] = cumPnl[t] / Math.max(avgCap, minFloor);
      }
      behaviorGap[t] = mwrCurve[t] - twrCurve[t];
    }

    // 基准指数
    const bmRaw = (bundle.benchmarks && bundle.benchmarks[benchmark])
      ? ffillBfill(bundle.benchmarks[benchmark].slice(iStart, iEnd + 1))
      : new Array(nDays).fill(1.0);
    const bmBase = bmRaw[0] > 0 ? bmRaw[0] : 1.0;
    const bmCurve = new Float64Array(nDays);
    const excessCurve = new Float64Array(nDays);
    for (let t = 0; t < nDays; t++) {
      bmCurve[t] = bmRaw[t] / bmBase - 1.0;
      excessCurve[t] = twrCurve[t] - bmCurve[t];
    }

    // 过去 N 日净申赎 & 未来 M 日收益（零未来函数）
    const flowW = Math.max(2, Math.min(120, parseInt(flow_window, 10) || 20));
    const fwdW = Math.max(2, Math.min(120, parseInt(fwd_window, 10) || 20));

    const rollingNFlow = new Array(nDays).fill(null);
    const rollingNFlowStrict = new Array(nDays).fill(null);
    const bmRollingNRet = new Array(nDays).fill(null);
    const twrRollingNRet = new Array(nDays).fill(null);
    const fwdMRet = new Array(nDays).fill(null);
    const sharesMa20 = new Array(nDays).fill(null);

    let winFlowSum = 0;
    let shSum20 = 0;
    for (let t = 0; t < nDays; t++) {
      winFlowSum += sFlow[t];
      if (t >= flowW) winFlowSum -= sFlow[t - flowW];
      rollingNFlow[t] = winFlowSum;
      if (t >= flowW - 1) rollingNFlowStrict[t] = winFlowSum;

      shSum20 += sShares[t];
      if (t >= 20) shSum20 -= sShares[t - 20];
      sharesMa20[t] = shSum20 / Math.min(t + 1, 20);

      if (t >= flowW) {
        if (bmRaw[t - flowW] > 0) bmRollingNRet[t] = (bmRaw[t] / bmRaw[t - flowW] - 1.0) * 100.0;
        twrRollingNRet[t] = ((1.0 + twrCurve[t]) / (1.0 + twrCurve[t - flowW]) - 1.0) * 100.0;
      }
      if (t + fwdW < nDays) {
        fwdMRet[t] = ((1.0 + twrCurve[t + fwdW]) / (1.0 + twrCurve[t]) - 1.0) * 100.0;
      }
    }

    // 有效散点对
    const scatterPoints = [];
    const xs = [], ys = [];
    for (let t = 0; t < nDays; t++) {
      if (rollingNFlowStrict[t] !== null && fwdMRet[t] !== null) {
        xs.push(rollingNFlowStrict[t]);
        ys.push(fwdMRet[t]);
        scatterPoints.push({
          date: dates[t],
          x: roundVal(rollingNFlowStrict[t], 2),
          y: roundVal(fwdMRet[t], 2),
        });
      }
    }

    const rollCorrWin = xs.length >= 15 ? Math.min(60, Math.max(15, Math.floor(xs.length / 3))) : 15;
    const minCorrPeriods = Math.max(10, Math.floor(rollCorrWin / 2));
    const rollingCorr = new Array(nDays).fill(null);
    for (let t = 0; t < nDays; t++) {
      const rx = [], ry = [];
      const from = Math.max(0, t - rollCorrWin + 1);
      for (let k = from; k <= t; k++) {
        if (rollingNFlowStrict[k] !== null && fwdMRet[k] !== null) {
          rx.push(rollingNFlowStrict[k]);
          ry.push(fwdMRet[k]);
        }
      }
      if (rx.length >= minCorrPeriods) {
        rollingCorr[t] = roundVal(pearsonCorr(rx, ry), 3);
      }
    }

    let overallCorr = null;
    let regLine = [];
    let posFlowWinRate = null;
    let posFlowAvgRet = null;
    if (xs.length >= 5) {
      overallCorr = pearsonCorr(xs, ys);
      const reg = linearRegression(xs, ys);
      if (reg) {
        const xMin = Math.min(...xs), xMax = Math.max(...xs);
        regLine = [
          [roundVal(xMin, 2), roundVal(reg.slope * xMin + reg.intercept, 2)],
          [roundVal(xMax, 2), roundVal(reg.slope * xMax + reg.intercept, 2)],
        ];
      }
      let posCnt = 0, posWin = 0, posRetSum = 0;
      for (let i = 0; i < xs.length; i++) {
        if (xs[i] > 0) {
          posCnt++;
          if (ys[i] > 0) posWin++;
          posRetSum += ys[i];
        }
      }
      if (posCnt > 0) {
        posFlowWinRate = (posWin / posCnt) * 100.0;
        posFlowAvgRet = posRetSum / posCnt;
      }
    }

    // KPIs
    const endAum = sAum[nDays - 1];
    const aumChange = endAum - startAum;
    const totalNetFlow = cumFlow[nDays - 1];
    const totalMarketPnl = cumPnl[nDays - 1];

    let cumInflow = 0, maxInflow = 0, inflowDays = 0;
    let cumOutflow = 0, maxOutflow = 0, outflowDays = 0;
    for (let t = 0; t < nDays; t++) {
      const f = sFlow[t];
      if (f > 0) {
        inflowDays++;
        cumInflow += f;
        if (f > maxInflow) maxInflow = f;
      } else if (f < 0) {
        outflowDays++;
        cumOutflow += f;
        if (f < maxOutflow) maxOutflow = f;
      }
    }

    const kpis = {
      etf_count: validCodes.length,
      trade_days: nDays,
      start_date: dates[0],
      end_date: dates[nDays - 1],
      start_aum: roundVal(startAum, 2),
      end_aum: roundVal(endAum, 2),
      aum_change: roundVal(aumChange, 2),
      aum_change_pct: roundVal(startAum > 0 ? (aumChange / startAum) * 100 : 0, 2),
      total_net_flow: roundVal(totalNetFlow, 2),
      total_net_flow_pct: roundVal(startAum > 0 ? (totalNetFlow / startAum) * 100 : 0, 2),
      share_change: roundVal(sShares[nDays - 1] - sShares[0], 2),
      total_market_pnl: roundVal(totalMarketPnl, 2),
      latest_day_flow: roundVal(sFlow[nDays - 1], 2),
      latest_day_aum: roundVal(endAum, 2),
      cum_inflow: roundVal(cumInflow, 2),
      max_inflow: roundVal(maxInflow, 2),
      inflow_day_ratio: roundVal((inflowDays / nDays) * 100, 1),
      cum_outflow: roundVal(cumOutflow, 2),
      max_outflow: roundVal(maxOutflow, 2),
      outflow_day_ratio: roundVal((outflowDays / nDays) * 100, 1),
      twr_pct: roundVal(twrCurve[nDays - 1] * 100, 2),
      mwr_pct: roundVal(mwrCurve[nDays - 1] * 100, 2),
      behavior_gap_pp: roundVal(behaviorGap[nDays - 1] * 100, 2),
      bm_pct: roundVal(bmCurve[nDays - 1] * 100, 2),
      excess_pct: roundVal(excessCurve[nDays - 1] * 100, 2),
      overall_corr: roundVal(overallCorr, 3),
      pos_flow_win_rate: roundVal(posFlowWinRate, 1),
      pos_flow_avg_ret: roundVal(posFlowAvgRet, 2),
    };

    return {
      params: {
        codes: validCodes,
        start_date: dates[0],
        end_date: dates[nDays - 1],
        benchmark,
        flow_window: flowW,
        fwd_window: fwdW,
      },
      warnings,
      kpis,
      charts: {
        dates,
        cum_net_flow: Array.from(cumFlow, v => roundVal(v, 2)),
        daily_net_flow: Array.from(sFlow, v => roundVal(v, 2)),
        shares: Array.from(sShares, v => roundVal(v, 2)),
        shares_ma20: sharesMa20.map(v => roundVal(v, 2)),
        aum: Array.from(sAum, v => roundVal(v, 2)),
        sim_aum: Array.from(simAum, v => roundVal(v, 2)),
        twr_pct: Array.from(twrCurve, v => roundVal(v * 100, 2)),
        mwr_pct: Array.from(mwrCurve, v => roundVal(v * 100, 2)),
        behavior_gap_pct: Array.from(behaviorGap, v => roundVal(v * 100, 2)),
        bm_pct: Array.from(bmCurve, v => roundVal(v * 100, 2)),
        bm_close: bmRaw.map(v => roundVal(v, 2)),
        excess_pct: Array.from(excessCurve, v => roundVal(v * 100, 2)),
        rolling_n_flow: rollingNFlow.map(v => roundVal(v, 2)),
        bm_rolling_n_ret: bmRollingNRet.map(v => roundVal(v, 2)),
        twr_rolling_n_ret: twrRollingNRet.map(v => roundVal(v, 2)),
        rolling_corr: rollingCorr,
        rolling_corr_window: rollCorrWin,
        scatter_points: scatterPoints,
        scatter_reg_line: regLine,
      },
      details: perEtfStats,
    };
  }

  function buildCsvContent(res) {
    const p = res.params;
    const c = res.charts;
    const headers = [
      "交易日期", "总规模(亿元)", "模拟净值规模(亿元)", "总份额(亿份)",
      "当日净申赎(亿元)", "累计净申赎(亿元)", "时间加权收益TWR(%)",
      "资金加权收益MWR(%)", "行为损耗MWR-TWR(pp)", "基准收益(%)", "超额收益(%)",
      `过去${p.flow_window}日累计净申赎(亿元)`, `滚动相关系数(N=${p.flow_window},M=${p.fwd_window})`,
    ];
    const lines = [headers.join(",")];
    for (let i = 0; i < c.dates.length; i++) {
      lines.push([
        c.dates[i], c.aum[i], c.sim_aum[i], c.shares[i],
        c.daily_net_flow[i], c.cum_net_flow[i], c.twr_pct[i],
        c.mwr_pct[i], c.behavior_gap_pct[i], c.bm_pct[i], c.excess_pct[i],
        c.rolling_n_flow[i], c.rolling_corr[i],
      ].map(v => (v === null || v === undefined ? "" : v)).join(","));
    }
    return "\ufeff" + lines.join("\n");
  }

  const NT_CORE_CODES = [
    "510300", "510310", "510330", "159919",
    "510050", "510500", "512100", "560010",
    "159845", "159915",
  ];
  const DOUBLE_CHUANG_CODES = [
    "159915", "159949", "159952",
    "588000", "588080", "159781", "588400", "588300", "588330",
  ];

  function rollingPricePct(arr, win = 250, minP = 60) {
    const out = new Array(arr.length).fill(null);
    for (let i = 0; i < arr.length; i++) {
      if (i + 1 < minP) continue;
      const from = Math.max(0, i - win + 1);
      let hi = -Infinity, lo = Infinity;
      for (let k = from; k <= i; k++) {
        const v = arr[k];
        if (v !== null && v !== undefined) {
          if (v > hi) hi = v;
          if (v < lo) lo = v;
        }
      }
      if (hi > lo) {
        out[i] = Math.max(0, Math.min(100, ((arr[i] - lo) / (hi - lo)) * 100.0));
      }
    }
    return out;
  }

  function computeTimingSignals(bundle, startDate = null, endDate = null) {
    const ntRes = analyzeEtfFlow(bundle, { codes: NT_CORE_CODES, benchmark: "sh000300", flow_window: 20, fwd_window: 20 });
    const scRes = analyzeEtfFlow(bundle, { codes: DOUBLE_CHUANG_CODES, benchmark: "sz399006", flow_window: 20, fwd_window: 20 });

    const dates = ntRes.charts.dates;
    const n = dates.length;
    const scIdx = {};
    scRes.charts.dates.forEach((d, i) => { scIdx[d] = i; });

    const kcAll = (bundle.benchmarks && bundle.benchmarks["sh000688"])
      ? ffillBfill(bundle.benchmarks["sh000688"])
      : new Array(bundle.dates.length).fill(null);
    const kcMap = {};
    bundle.dates.forEach((d, i) => { kcMap[d] = kcAll[i]; });

    const hs300 = ntRes.charts.bm_close;
    const cyb = dates.map(d => (scIdx[d] !== undefined ? scRes.charts.bm_close[scIdx[d]] : null));
    const kc50 = dates.map(d => kcMap[d] ?? null);
    const ntF1 = ntRes.charts.daily_net_flow;
    const ntF20 = ntRes.charts.rolling_n_flow;
    const scF1 = dates.map(d => (scIdx[d] !== undefined ? scRes.charts.daily_net_flow[scIdx[d]] : 0));
    const scF20 = dates.map(d => (scIdx[d] !== undefined ? scRes.charts.rolling_n_flow[scIdx[d]] : 0));

    const ntF60 = new Array(n).fill(0);
    const scF60 = new Array(n).fill(0);
    const cybMa20 = new Array(n).fill(null);
    let sNt = 0, sSc = 0, sCyb = 0;
    for (let i = 0; i < n; i++) {
      sNt += ntF1[i] || 0;
      if (i >= 60) sNt -= ntF1[i - 60] || 0;
      ntF60[i] = sNt;

      sSc += scF1[i] || 0;
      if (i >= 60) sSc -= scF1[i - 60] || 0;
      scF60[i] = sSc;

      sCyb += cyb[i] || 0;
      if (i >= 20) sCyb -= cyb[i - 20] || 0;
      cybMa20[i] = sCyb / Math.min(i + 1, 20);
    }

    const hsPct = rollingPricePct(hs300);
    const cybPct = rollingPricePct(cyb);
    const kcPct = rollingPricePct(kc50);

    const buyFlowTh = 850.0, sellFlowTh = -750.0, buyPctTh = 30.0, sellPctTh = 75.0;
    const sigs = [];
    for (let i = 0; i < n; i++) {
      const f = ntF20[i], p = hsPct[i];
      if (f === null || p === null) sigs.push("NEUTRAL");
      else if (f >= buyFlowTh && p <= buyPctTh) sigs.push("BUY_HIGH_PROB");
      else if (f <= sellFlowTh && p >= sellPctTh) sigs.push("SELL_TOP_WARN");
      else if (f >= 400.0 && p <= 40.0) sigs.push("WATCH_BUY");
      else if (f <= -400.0 && p >= 70.0) sigs.push("WATCH_SELL");
      else sigs.push("NEUTRAL");
    }

    // 区间截取
    const keepIdx = [];
    for (let i = 0; i < n; i++) {
      if (startDate && dates[i] < startDate) continue;
      if (endDate && dates[i] > endDate) continue;
      keepIdx.push(i);
    }
    const buyMarks = [], sellMarks = [];
    let lastBuy = -999, lastSell = -999;
    keepIdx.forEach((origI, pos) => {
      if (sigs[origI] === "BUY_HIGH_PROB" && pos - lastBuy >= 15) {
        buyMarks.push({
          date: dates[origI], hs300: roundVal(hs300[origI], 2), cyb: roundVal(cyb[origI], 2),
          kc50: roundVal(kc50[origI], 2), nt_flow_20d: roundVal(ntF20[origI], 1), hs300_pct: roundVal(hsPct[origI], 1),
        });
        lastBuy = pos;
      } else if (sigs[origI] === "SELL_TOP_WARN" && pos - lastSell >= 15) {
        sellMarks.push({
          date: dates[origI], hs300: roundVal(hs300[origI], 2), cyb: roundVal(cyb[origI], 2),
          kc50: roundVal(kc50[origI], 2), nt_flow_20d: roundVal(ntF20[origI], 1), hs300_pct: roundVal(hsPct[origI], 1),
        });
        lastSell = pos;
      }
    });

    const lastI = keepIdx[keepIdx.length - 1];
    const sig = sigs[lastI];
    const nt_f20 = roundVal(ntF20[lastI], 1) || 0;
    const nt_f60 = roundVal(ntF60[lastI], 1) || 0;
    const sc_f20 = roundVal(scF20[lastI], 1) || 0;
    const sc_f60 = roundVal(scF60[lastI], 1) || 0;
    const hs_p = roundVal(hsPct[lastI], 1);
    const cyb_p = roundVal(cybPct[lastI], 1);
    const cyb_above = cyb[lastI] >= cybMa20[lastI];
    const signStr = (v) => (v > 0 ? `+${v}` : `${v}`);

    let headline, action_tip, sc_tip;
    if (sig === "BUY_HIGH_PROB") {
      headline = "高胜率左侧买入提醒：国家队脉冲护盘 + 指数极低位共振";
      action_tip = `汇金十大宽基近 20 日净流入 +${nt_f20} 亿元（阈值 ≥+850 亿），且沪深300 处于近 1 年 ${hs_p}% 极低分位（≤30%）。历史同类信号未来 60 日上涨胜率 87.8%~93.9%，建议按 60~120 交易日周期分 2~3 批左侧布局。`;
      sc_tip = `双创专属节奏：双创主力近 20 日净流入 ${signStr(sc_f20)} 亿、创业板指分位 ${cyb_p}%（${cyb_above ? "已站上" : "暂未站上"} MA20）。大盘总控已亮绿灯；双创左侧磨底波动较大，建议先建大盘底仓，双创分 3 批低吸或待站稳 MA20 确认后加仓，控制单笔仓位。`;
    } else if (sig === "SELL_TOP_WARN") {
      headline = "高位见顶派发提醒：国家队大规模净流出 + 指数极高位";
      action_tip = `汇金十大宽基近 20 日净流出 ${nt_f20} 亿元（阈值 ≤-750 亿），且沪深300 处于近 1 年 ${hs_p}% 极高位（≥75%）。历史同类信号未来 120 日上涨胜率仅 14.5%~15.7%，建议分批止盈降仓、防范中期回撤。`;
      sc_tip = "双创专属节奏：大盘平准资金正在高位派发，高贝塔双创品种极易出现急跌回撤，建议同步兑现双创浮盈或严格收紧止盈线。";
    } else if (sig === "WATCH_BUY") {
      headline = "低位蓄势观察：国家队持续净流入，接近脉冲阈值";
      action_tip = `汇金十大宽基近 20 日净流入 +${nt_f20} 亿，沪深300 处于 ${hs_p}% 偏低分位，可加入重点观察，等待脉冲突破 +850 亿确认。`;
      sc_tip = `双创主力近 20 日净申赎 ${signStr(sc_f20)} 亿，创业板指分位 ${cyb_p}%，保持耐心观察，不急于重仓。`;
    } else if (sig === "WATCH_SELL") {
      headline = "高位减持警示：国家队逢高兑现，注意仓位风控";
      action_tip = `汇金十大宽基近 20 日净流出 ${nt_f20} 亿，沪深300 处于 ${hs_p}% 偏高位，建议逐步兑现部分利润，不追高加仓。`;
      sc_tip = "双创波动较大，高位阶段建议逢反弹减仓锁定收益。";
    } else {
      headline = "中性震荡区：未触发极值买卖共振";
      action_tip = `汇金十大宽基近 20 日净申赎 ${signStr(nt_f20)} 亿，沪深300 分位 ${hs_p}%。历史显示温和申赎区间胜率接近随机，建议维持底仓、等待极值信号。`;
      sc_tip = `双创主力近 20 日净申赎 ${signStr(sc_f20)} 亿，创业板指分位 ${cyb_p}%，按个股/行业景气度与趋势纪律操作。`;
    }

    return {
      thresholds: { buy_flow_20d: buyFlowTh, sell_flow_20d: sellFlowTh, buy_pct_250: buyPctTh, sell_pct_250: sellPctTh },
      latest: {
        date: dates[lastI], signal: sig, headline, action_tip, sc_tip,
        nt_flow_20d: nt_f20, nt_flow_60d: nt_f60, sc_flow_20d: sc_f20, sc_flow_60d: sc_f60,
        hs300_close: roundVal(hs300[lastI], 2), hs300_pct_250: hs_p,
        cyb_close: roundVal(cyb[lastI], 2), cyb_pct_250: cyb_p, cyb_above_ma20: cyb_above,
        kc50_close: roundVal(kc50[lastI], 2), kc50_pct_250: roundVal(kcPct[lastI], 1),
      },
      series: {
        dates: keepIdx.map(i => dates[i]),
        nt_flow_20d: keepIdx.map(i => roundVal(ntF20[i], 1)),
        sc_flow_20d: keepIdx.map(i => roundVal(scF20[i], 1)),
        hs300_pct_250: keepIdx.map(i => roundVal(hsPct[i], 1)),
        cyb_pct_250: keepIdx.map(i => roundVal(cybPct[i], 1)),
        kc50_pct_250: keepIdx.map(i => roundVal(kcPct[i], 1)),
        hs300: keepIdx.map(i => roundVal(hs300[i], 2)),
        cyb: keepIdx.map(i => roundVal(cyb[i], 2)),
        kc50: keepIdx.map(i => roundVal(kc50[i], 2)),
        signals: keepIdx.map(i => sigs[i]),
      },
      buy_marks: buyMarks,
      sell_marks: sellMarks,
    };
  }

  global.JiaoyanEngine = { analyzeEtfFlow, buildCsvContent, computeTimingSignals };
})(typeof window !== "undefined" ? window : globalThis);

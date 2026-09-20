#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Validate a KAT-Ashare market-state report before it becomes CIO input."""
from __future__ import annotations

import argparse
import pathlib
import re
import sys


REQUIRED_HEADINGS = [
    "ASOF:",
    "REGIME:",
    "## 数据来源与质量",
    "## 交易日历",
    "## 隔夜和周末气压计",
    "## A股指数与风格",
    "## 成交量、宽度与微观结构",
    "## 宽基ETF与疑似承接资金",
    "## 核心资产与公募重仓代理",
    "## 两融、游资与短线情绪",
    "## 量化生态代理指标",
    "## 行业与主题轮动",
    "## 国内利率、汇率与流动性",
    "## 通胀、增长与就业",
    "## 商品、黄金与能源",
    "## 外围市场状态",
    "## 政策、监管与事件环境",
    "## 地缘风险",
    "## 市场状态结论",
]

REQUIRED_SIGNAL_GROUPS = {
    "成交量/成交额": ["成交量", "成交额"],
    "A50/CNH/DXY/铜": ["A50", "CNH", "DXY", "铜"],
    "宽基ETF": ["ETF", "沪深300ETF", "中证500ETF", "科创50ETF"],
    "核心资产": ["核心资产", "公募重仓", "贵州茅台", "宁德时代"],
    "两融/融资买入": ["融资买入", "两融", "融资余额"],
    "短线情绪": ["连板", "炸板", "涨停", "跌停"],
    "量化生态": ["量化", "小市值", "动量", "反转"],
    "国债/利率": ["国债", "收益率", "Shibor", "DR007"],
    "汇率/人民币": ["USD/CNY", "USD/CNH", "人民币", "汇率"],
    "黄金/商品": ["黄金", "原油", "铜", "商品"],
    "通胀": ["CPI", "PPI", "通胀"],
    "就业": ["就业", "失业", "非农", "PMI 就业", "PMI就业"],
    "外围市场": ["美股", "纳斯达克", "道指", "标普", "恒生", "日经", "韩国", "KOSPI", "台湾"],
    "地缘风险": ["地缘", "霍尔木兹", "伊朗", "冲突", "战争"],
    "政策监管": ["政策", "监管", "证监会", "交易所"],
    "再融资/可转债": ["再融资", "可转债", "定增"],
    "来源链接": ["http://", "https://"],
}

FORBIDDEN_OPERATION_PATTERNS = [
    r"今日风险档位",
    r"是否允许新开仓",
    r"最大可用\s*gross",
    r"单笔亏损预算",
    r"交易许可",
    r"订单建议",
    r"不下交易指令",
    r"下单",
]


def has_any(text: str, needles: list[str]) -> bool:
    return any(needle in text for needle in needles)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=pathlib.Path)
    args = parser.parse_args()

    text = args.path.read_text(encoding="utf-8")
    errors: list[str] = []

    for heading in REQUIRED_HEADINGS:
        if heading not in text:
            errors.append(f"missing heading/prefix: {heading}")

    for label, needles in REQUIRED_SIGNAL_GROUPS.items():
        if not has_any(text, needles):
            errors.append(f"missing signal group: {label} ({' / '.join(needles)})")

    for pattern in FORBIDDEN_OPERATION_PATTERNS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            errors.append(f"forbidden portfolio-operation phrase: {pattern}")

    if "接口不可用" in text and ("公开" not in text and "官网" not in text and "搜索" not in text):
        errors.append("mentions unavailable interface without public-source/search fallback")

    if errors:
        print("MARKET_STATE_VALIDATE_FAIL")
        for err in errors:
            print(f"- {err}")
        return 1

    print(f"MARKET_STATE_VALIDATE_OK {args.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

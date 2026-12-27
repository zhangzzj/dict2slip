#!/usr/bin/env python3
"""把基座模型量化为可被 SGLang 直接加载的低比特权重（方向二）。

⚠️ 状态说明：本脚本是**待卡验证**的模板，尚未在赛事卡（AMD Radeon PRO W7900D 48GB）
上跑过，因此不附带任何性能或精度数字。开赛后按下面顺序做，并如实记录每一步：

    1) 先量基线：原始 bf16 权重 + SGLang，跑 bench_serving / sgl-eval
    2) 再量化：本脚本产出 INT4(AWQ) 或 FP8 权重
    3) 同参数量化版：再跑一遍同样两个脚本，把两组数字放同一张表

为什么默认走 AWQ 而不是随便挑个算法：SGLang 对 AWQ 的加载路径最成熟
（`--quantization awq`），FP8 次之（`--quantization fp8`）。MoE 结构
（-A3B 这类）在部分量化工具上会报 unsupported module，脚本里给了退路，
但退路同样要自己跑通再写进文档，不要把"应该可以"写进提交材料。

用法（在装好量化工具的实例上）：
    python scripts/quantize_int4.py --model /models/Qwen4-35B --out /models/Qwen4-35B-AWQ --backend awq
    python scripts/quantize_int4.py --model /models/Qwen4-35B --out /models/Qwen4-35B-FP8 --backend fp8
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def preflight(model_path: Path) -> dict:
    """先看清手里是什么模型，再决定能不能量化——比量化到一半报错划算。"""
    cfg_path = model_path / "config.json"
    if not cfg_path.is_file():
        raise SystemExit(f"✗ {model_path} 下没有 config.json，确认模型路径")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    info = {
        "architectures": cfg.get("architectures"),
        "model_type": cfg.get("model_type"),
        "num_hidden_layers": cfg.get("num_hidden_layers"),
        "hidden_size": cfg.get("hidden_size"),
        "is_moe": bool(cfg.get("num_experts") or cfg.get("num_local_experts")
                       or cfg.get("n_routed_experts")),
        "dtype": cfg.get("torch_dtype") or cfg.get("dtype"),
    }
    log(f"模型自检：{json.dumps(info, ensure_ascii=False)}")
    if info["is_moe"]:
        log("⚠️ 检测到 MoE 结构：AWQ/GPTQ 对专家层支持不稳定，失败就退 FP8（见 --backend fp8）")
    return info


def quantize_awq(model: Path, out: Path, bits: int) -> None:
    try:
        from awq import AutoAWQForCausalLM
        from transformers import AutoTokenizer
    except ImportError:
        raise SystemExit("✗ 缺少 autoawq：pip install autoawq（注意与当前 torch 版本匹配）")
    log(f"加载 {model} …")
    tok = AutoTokenizer.from_pretrained(str(model), trust_remote_code=True)
    m = AutoAWQForCausalLM.from_pretrained(str(model), trust_remote_code=True,
                                           low_cpu_mem_usage=True, device_map="auto")
    # 校准语料用中性文本：填单场景的字段分布靠评测集覆盖，不在这里造业务数据
    calib = [
        "银行柜面转账业务办理指引：核对收款人户名与账号，确认金额大小写一致。",
        "转账用途包括货款、工资、房租、报销、保证金等常见类目。",
        "单笔超过限额的转账需要走大额审批流程，柜员应提示客户。",
        "客户口述金额时可能出现口语表达，例如三万二表示三万二千元。",
    ]
    log("开始量化（这一步在 48GB 单卡上预计数十分钟，视模型规模而定）")
    m.quantize(tok, quant_config={"zero_point": True, "q_group_size": 128,
                                  "w_bit": bits, "version": f"GEMM"},
               calib_data=calib)
    out.mkdir(parents=True, exist_ok=True)
    m.save_quantized(str(out))
    tok.save_pretrained(str(out))
    log(f"✓ 完成，权重已写入 {out}")


def quantize_fp8(model: Path, out: Path) -> None:
    """FP8 动态量化：MoE 更稳，SGLang 用 --quantization fp8 直接加载。"""
    try:
        from llmcompressor.transformers import oneshot
        from llmcompressor.modifiers.quantization import QuantizationModifier
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError:
        raise SystemExit("✗ 缺少 llmcompressor：pip install llmcompressor")
    log(f"加载 {model}（bf16）…")
    tok = AutoTokenizer.from_pretrained(str(model), trust_remote_code=True)
    m = AutoModelForCausalLM.from_pretrained(str(model), torch_dtype="auto",
                                             device_map="auto", trust_remote_code=True)
    recipe = QuantizationModifier(targets="Linear", scheme="FP8_DYNAMIC", ignore=["lm_head"])
    log("开始 FP8 动态量化")
    oneshot(model=m, recipe=recipe)
    out.mkdir(parents=True, exist_ok=True)
    m.save_pretrained(str(out), safe_serialization=True)
    tok.save_pretrained(str(out))
    log(f"✓ 完成，权重已写入 {out}")


def main() -> int:
    ap = argparse.ArgumentParser(description="方向二：低比特量化（待卡验证模板）")
    ap.add_argument("--model", required=True, help="原始模型目录")
    ap.add_argument("--out", required=True, help="量化权重输出目录")
    ap.add_argument("--backend", choices=["awq", "fp8"], default="awq")
    ap.add_argument("--bits", type=int, default=4, help="AWQ 位宽，默认 4")
    args = ap.parse_args()

    model, out = Path(args.model), Path(args.out)
    preflight(model)

    t0 = time.time()
    if args.backend == "awq":
        quantize_awq(model, out, args.bits)
    else:
        quantize_fp8(model, out)

    manifest = {
        "backend": args.backend,
        "bits": args.bits if args.backend == "awq" else 8,
        "source": str(model),
        "output": str(out),
        "elapsed_sec": int(time.time() - t0),
        "note": "本文件只记录量化过程参数；精度与性能数字以 bench_serving / sgl-eval 的实测输出为准",
    }
    (out / "quantize_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"✓ 清单已写入 {out / 'quantize_manifest.json'}")
    log(f"下一步：python3 -m sglang.launch_server --model-path {out} "
        f"--quantization {args.backend} --port 30000")
    return 0


if __name__ == "__main__":
    sys.exit(main())

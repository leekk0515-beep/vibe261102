"""
니켈 나노입자 AI 합성 — 명령줄 도구

    python ni_cli.py suggest [-k 3]                 다음 실험 추천
    python ni_cli.py add C_NI R_OH R_HZ R_P SIZE    실측 결과 입력 (SIZE: nm)
    python ni_cli.py predict C_NI R_OH R_HZ R_P     입경 예측
    python ni_cli.py best                           최종 레시피 (40 nm)
    python ni_cli.py list                           실험 데이터 보기
    python ni_cli.py demo [-n 15] [--reset]         가상 반응기로 자동 최적화
    python ni_cli.py reset                          실험 데이터 삭제
    python ni_cli.py compare [-k 5]                 모델 4종 교차검증 비교

    공통 옵션 --model gp|poly|rf|xgb  (기본 gp)
      gp   Gaussian Process      poly  Polynomial Regression (2차)
      rf   Random Forest         xgb   XGBoost
    예) python ni_cli.py --model xgb suggest
"""

import argparse
import sys

import numpy as np

import ni_model as m

sys.stdout.reconfigure(encoding="utf-8")


def show(s: m.Suggestion, idx: int | None = None):
    head = f"[{s.kind}{' #' + str(idx) if idx else ''}]"
    pred = "예측 불가(데이터 부족)" if np.isnan(s.pred_nm) else \
        f"예측 {s.pred_nm:.1f} nm (95% {s.low_nm:.1f}–{s.high_nm:.1f})"
    print(f"\n{head} {pred}")
    print(s.recipe.procedure())


def main():
    ap = argparse.ArgumentParser(description="회분식 반응기 니켈 나노입자 AI 합성 (목표 40 nm)")
    ap.add_argument("--model", choices=list(m.MODELS), default=m.DEFAULT_MODEL,
                    help="예측 모델: " + ", ".join(f"{k}={v[0]}" for k, v in m.MODELS.items()))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("suggest"); p.add_argument("-k", type=int, default=3)
    p = sub.add_parser("add")
    for k in m.VAR_KEYS:
        p.add_argument(k, type=float)
    p.add_argument("size", type=float); p.add_argument("--note", default="")
    p = sub.add_parser("predict")
    for k in m.VAR_KEYS:
        p.add_argument(k, type=float)
    sub.add_parser("best"); sub.add_parser("list"); sub.add_parser("reset")
    p = sub.add_parser("compare"); p.add_argument("-k", type=int, default=5, help="교차검증 겹 수")
    p = sub.add_parser("demo"); p.add_argument("-n", type=int, default=15)
    p.add_argument("--reset", action="store_true")
    a = ap.parse_args()

    store, opt = m.ExperimentStore(), m.NiOptimizer(model=a.model)
    df = store.load()
    if a.cmd in ("suggest", "predict", "best", "demo"):
        print(f"[모델] {opt.model_name}")

    if a.cmd == "suggest":
        for i, s in enumerate(opt.suggest(df, k=a.k), 1):
            show(s, i)
    elif a.cmd == "add":
        r = m.Recipe(a.c_ni, a.r_oh, a.r_hz, a.r_p)
        df = store.add(r, a.size, source="real", note=a.note)
        print(f"저장 완료 (총 {len(df)}건): {m.DATA_FILE}")
    elif a.cmd == "predict":
        if not opt.fit(df):
            sys.exit("데이터가 3건 이상 필요합니다.")
        med, lo, hi = (float(v[0]) for v in opt.predict(np.array([a.c_ni, a.r_oh, a.r_hz, a.r_p])))
        print(f"예측 입경 {med:.1f} nm (95% {lo:.1f}–{hi:.1f} nm)")
    elif a.cmd == "best":
        s = opt.best_recipe(df)
        if s is None:
            sys.exit("데이터가 3건 이상 필요합니다.")
        show(s); print("\n" + "\n".join(f"  {k}: {v:.3f}" for k, v in s.recipe.amounts().items()))
    elif a.cmd == "list":
        print(df.to_string(index=False) if len(df) else "데이터 없음")
    elif a.cmd == "reset":
        store.clear(); print("실험 데이터를 삭제했습니다.")
    elif a.cmd == "demo":
        if a.reset:
            store.clear()

        def cb(i, s, size):
            print(f"{i:2d}회 [{s.kind}] c_Ni={s.recipe.c_ni:.3f} NaOH={s.recipe.r_oh:.2f} "
                  f"N2H4={s.recipe.r_hz:.2f} P={s.recipe.r_p:.3f} → {size:.1f} nm")
        df = m.run_closed_loop(a.n, store, callback=cb, model=a.model)
        err = (df["size_nm"] - m.TARGET_NM).abs()
        print(f"\n최소 오차 {err.min():.2f} nm (실험 {int(df.loc[err.idxmin(), 'id'])}번)")
        s = m.NiOptimizer(model=a.model).best_recipe(df)
        show(s)
    elif a.cmd == "compare":
        try:
            res = m.cross_validate(df, k=a.k)
        except ValueError as e:
            sys.exit(str(e))
        print(f"{len(df)}건, {min(a.k, len(df))}-겹 교차검증 (RMSE 낮은 순)\n")
        print(res.drop(columns="key").round(3).to_string(index=False))
        print("\n↓ RMSE·MAE·MAPE 는 낮을수록, ↑ R² 는 1에 가까울수록 좋습니다. "
              "95%구간 포함률은 95%에 가까울수록 불확실성 추정이 믿을 만합니다.")
        print(f"\n추천: --model {res.loc[0, 'key']}  ({res.loc[0, '모델']})")


if __name__ == "__main__":
    main()

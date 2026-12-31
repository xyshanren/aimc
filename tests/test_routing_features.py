"""离线路由特征/缓存 (gateway/routing_features.py) 测试 (2026-12-31)

覆盖:
- extract_prompt_features: 请求统计头 + 文本特征 (代码围栏/URL/中文占比)
- load_feature_index / lookup_exact: 读 jsonl 特征库 + 精确命中
- knn_predict: 标准化 kNN 预测档位/难度, exclude_digest, 空库返回 None

跑法: python -m pytest tests/test_routing_features.py -v
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway import routing_features as rf  # noqa: E402


SAMPLE_STATE = (
    "请求统计: 消息数=12 用户轮次=3 工具调用=有 含代码=是 含图片=否 请求字符数=2048\n"
    "---\n"
    "[user] 帮我写一个 python 脚本 ```python\nprint(1)\n``` 参考 https://example.com/doc 中文说明"
)


def test_extract_prompt_features():
    feats = rf.extract_prompt_features(SAMPLE_STATE)
    assert feats["n_messages"] == 12 and feats["user_turns"] == 3
    assert feats["has_tools"] == 1 and feats["has_code"] == 1 and feats["has_image"] == 0
    assert feats["chars"] == len(SAMPLE_STATE)
    assert feats["n_code_fences"] == 2
    assert feats["n_urls"] == 1
    assert 0 < feats["cjk_ratio"] < 1
    # 无统计头 → 文本特征仍可算
    f2 = rf.extract_prompt_features("纯文本 hello")
    assert f2["n_messages"] is None and f2["has_tools"] == 0 and f2["chars"] == len("纯文本 hello")


def test_load_index_and_lookup(tmp_path):
    p = tmp_path / "feat.jsonl"
    p.write_text(
        json.dumps({"prompt_digest": "d1", "features": {"chars": 10},
                    "decision": {"tier": {"choice": "strong"}}}) + "\n"
        + "not-json\n"
        + json.dumps({"prompt_digest": "d2", "features": {"chars": 20},
                      "decision": {"tier": {"choice": "flagship"}}}) + "\n",
        encoding="utf-8",
    )
    idx = rf.load_feature_index(str(p))
    assert set(idx) == {"d1", "d2"}
    assert rf.lookup_exact("d1", idx)["features"]["chars"] == 10
    assert rf.lookup_exact("nope", idx) is None
    assert rf.lookup_exact("d1", {}) is None
    assert rf.load_feature_index(str(tmp_path / "missing.jsonl")) == {}


def test_knn_predict():
    def _rec(digest, chars, has_code, tier, diff):
        return {
            "prompt_digest": digest,
            "features": {"chars": chars, "n_messages": 2, "user_turns": 1,
                         "has_tools": 0, "has_code": has_code, "has_image": 0,
                         "n_code_fences": 0, "n_urls": 0, "cjk_ratio": 0.5},
            "decision": {"tier": {"choice": tier},
                         "difficulty": {"score": diff}},
        }

    index = [
        _rec("a", 100, 0, "light", 0.5),
        _rec("b", 110, 0, "light", 0.6),
        _rec("c", 9000, 1, "flagship", 3.5),
        _rec("d", 9500, 1, "flagship", 3.8),
        _rec("e", 5000, 1, "strong", 2.0),
    ]
    # 查询接近 light 簇
    q_small = {"chars": 105, "n_messages": 2, "user_turns": 1, "has_tools": 0,
               "has_code": 0, "has_image": 0, "n_code_fences": 0, "n_urls": 0,
               "cjk_ratio": 0.5}
    res = rf.knn_predict(q_small, index, k=2)
    assert res["tier"] == "light" and res["difficulty"] == 0.55
    assert res["neighbors"] == ["a", "b"] or set(res["neighbors"]) == {"a", "b"}
    # 查询接近 flagship 簇
    q_big = dict(q_small, chars=9200, has_code=1)
    res2 = rf.knn_predict(q_big, index, k=2)
    assert res2["tier"] == "flagship"
    # exclude_digest: 排除自身后仍可预测
    res3 = rf.knn_predict(q_small, index, k=2, exclude_digest="a")
    assert "a" not in res3["neighbors"]
    # 空库 / 无有效决策 → None
    assert rf.knn_predict(q_small, []) is None
    assert rf.knn_predict(q_small, [{"prompt_digest": "x", "features": {}, "decision": {}}]) is None

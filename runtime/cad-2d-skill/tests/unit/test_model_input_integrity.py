import pytest

from cad_skill_core.modeling3d.pipeline3d import load_model3d_spec


@pytest.mark.parametrize(
    ("raw", "diagnostic"),
    [
        ('{"parts":[{"d": 10, "d": 30}]}', "重复字段"),
        ('{"diameter": 20, "diame\\u0074er": 30}', "重复字段"),
        ('{"distance": NaN}', "非有限数值"),
        ('{"distance": -Infinity}', "非有限数值"),
        ('{"distance": 1e999}', "非有限数值"),
    ],
)
def test_ambiguous_model_parameters_fail_before_generation(tmp_path, raw, diagnostic):
    path = tmp_path / "part.json"
    path.write_text(raw, encoding="utf-8-sig")
    with pytest.raises(ValueError, match=diagnostic):
        load_model3d_spec(path)
    assert list(tmp_path.iterdir()) == [path]

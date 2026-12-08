import pytest
import fullstack.address as mod

CASES = [
    ("adr_token_parse", (1,)),
    ("adr_cascade_filter", (1,)),
    ("adr_region_code_check", (1,)),
    ("adr_submit_block", (1,)),
    ("adr_item_pk", (1,)),
    ("adr_recent_fill", (1,)),
    ("load_address", (1,)),
    ("build_address", (1,)),
    ("render_address", (1,)),
    ("validate_address", (1,)),
    ("metrics_address", (1,)),
    ("audit_address", (1,)),
    ("fallback_address", (1,)),
    ("determinism_address", (1,)),
    ("replay_address", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None

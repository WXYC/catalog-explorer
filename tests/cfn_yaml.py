"""Load CloudFormation and SAM templates in tests.

``yaml.safe_load`` rejects CloudFormation's short-form tags (``!Ref``, ``!Sub``, ``!GetAtt``). This loader keeps each
tagged node as ``{"!Tag": value}``, so tests can assert on what a property references.
"""

from pathlib import Path
from typing import Any

import yaml


class CfnLoader(yaml.SafeLoader):
    """A ``SafeLoader`` that accepts every ``!`` tag."""


def _construct_tag(loader: CfnLoader, tag_suffix: str, node: yaml.Node) -> dict[str, Any]:
    value: Any
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        assert isinstance(node, yaml.MappingNode)
        value = loader.construct_mapping(node, deep=True)
    return {f"!{tag_suffix}": value}


CfnLoader.add_multi_constructor("!", _construct_tag)


def load_template(path: Path) -> dict[str, Any]:
    """Parse the template at ``path``."""
    loaded = yaml.load(path.read_text(), Loader=CfnLoader)  # noqa: S506 - SafeLoader subclass
    assert isinstance(loaded, dict)
    return loaded


def of_type(template: dict[str, Any], kind: str) -> dict[str, Any]:
    """Return all ``Resources`` entries in ``template`` whose ``Type`` equals ``kind``."""
    resources: dict[str, Any] = template["Resources"]
    return {name: r for name, r in resources.items() if r["Type"] == kind}

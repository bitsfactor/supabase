#!/usr/bin/env python3
"""渲染 Patroni 配置:patroni.yml 里的 $VAR 用环境变量替换。"""
import os
import re
import string
import sys

# 只有这几项有缺省值。其余(端口、必须一致的参数、口令)一律必填,缺了大声失败,不留悄悄走错的缺省:
# PT_PG_PORT / PT_REST_PORT(登记给别的成员的发布端口)、PT_PG_LISTEN_PORT / PT_REST_LISTEN_PORT(容器内监听,由编排文件给)、PT_MAX_*(取自 production/params.env)。
ENV_DEFAULTS = {
    "PT_SCOPE": "supabase-main",
    "PT_NOSYNC": "false",
    "PT_NOFAILOVER": "false",
}


class Env(dict):
    def __missing__(self, key):
        if key in ENV_DEFAULTS:
            return ENV_DEFAULTS[key]
        raise SystemExit(f"render.py: environment variable {key} is required")


def invalid_password_fields(values: dict) -> list:
    """认证口令只允许至少16位ASCII字母数字及._-；只返回非法键名。"""
    invalid = []
    for key in ('PT_REST_PASSWORD', 'PT_SUPERUSER_PASSWORD', 'PT_REPL_PASSWORD'):
        if key not in values:
            continue
        value = values[key]
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._-]{16,}', value):
            invalid.append(key)
    return invalid


def render_configuration(template_text: str, values: dict) -> str:
    """用实际环境值在YAML节点层生成完整配置，不写文件或输出认证值。"""
    invalid = invalid_password_fields(values)
    if invalid:
        raise ValueError('render.py: invalid password fields: ' + ', '.join(invalid))
    import yaml
    env = Env(values)
    visited = set()
    def substitute(node):
        if id(node) in visited:
            return
        visited.add(id(node))
        if isinstance(node, yaml.ScalarNode) and "$" in node.value:
            value = string.Template(node.value).substitute(env)
            if node.style is None:
                scalar = yaml.compose(value)
                if not isinstance(scalar, yaml.ScalarNode):
                    raise ValueError("render.py: invalid scalar environment value")
                node.tag, node.value = scalar.tag, scalar.value
            else:
                node.value = value
        elif isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                substitute(key)
                substitute(value)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                substitute(item)
    try:
        root = yaml.compose(template_text)
        substitute(root)
        configuration = yaml.safe_load(yaml.serialize(root))
    except yaml.YAMLError:
        raise ValueError("render.py: invalid YAML configuration") from None
    try:
        return yaml.safe_dump(configuration, default_flow_style=False)
    except yaml.YAMLError:
        raise ValueError("render.py: invalid YAML configuration") from None


def main(template_path: str) -> None:
    sys.stdout.write(render_configuration(open(template_path).read(), dict(os.environ)))


if __name__ == "__main__":
    main(sys.argv[1])

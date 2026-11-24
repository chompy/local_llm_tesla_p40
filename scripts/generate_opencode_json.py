#!/usr/bin/env python3
"""
Build an OpenCode runtime config from a template plus the model definition YAML.

Starts from the repo's OpenCode config template (config/opencode.json.tmpl) and
fills in the few values that differ per model by plain find-and-replace of the
$PLACEHOLDERS below, then writes the finished config into the isolated OpenCode
home at .runtime/opencode/.config/opencode/opencode.json (or --output).
start_opencode.sh then launches `opencode serve` with OPENCODE_CONFIG pointed at
that file, so the template + the model YAML are the single source of truth
instead of ~/.config/opencode/opencode.json.

The provider block is pre-set in the template (npm package, display name,
variants); only these placeholders are substituted:
- $PROVIDER_KEY:          constant 'local' — the id OpenCode shows as local/<model_key>
- $PROVIDER_BASE_URL:     http://<host>:<port>, so the endpoint tracks the port in
                           the model configs (no /v1 suffix — with this llama-server
                           build the openai-compatible provider breaks when present)
- $MODEL_KEY:             model_key from the YAML
- $MODEL_NAME:            display name derived from model_key (title-cased)
- $MODEL_CONTEXT_LENGTH:  per-slot window = --ctx-size divided by -np — this
                            llama-server build treats --ctx-size as the TOTAL token
                            budget across all parallel slots (server log: n_ctx_slot),
                            and OpenCode's limit is PER agent. REQUIRED: OpenCode's
                            schema needs both limit fields, and the template carries a
                            fixed limit block, so a YAML without --ctx-size is an error.
- $MODEL_OUTPUT_LIMIT:    -n/--predict when present (the per-response max_tokens sent
                           to llama-server), otherwise DEFAULT_OUTPUT_LIMIT.

Everything else in the generated config — including the model's variants block —
comes verbatim from the template, so new model-level settings only need a template
edit. The template is not valid JSON on its own (unquoted placeholder values); the
generator validates that the substituted output parses as JSON and that no
placeholder was left behind.
"""

import yaml
import json
import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from model_config import load_model_config


# Fallback per-response output limit. llama-server itself is unlimited by default
# (n_predict = -1), so this value only bounds what OpenCode requests per response.
# 16K leaves room for long agentic responses/tool calls; override it by adding
# "-n": <N> (or "--predict") to a model's args mapping in config/models/.
DEFAULT_OUTPUT_LIMIT = 16384

# Where the finished config lands by default: inside the isolated OpenCode home
# that start_opencode.sh re-roots via HOME (REPO_ROOT/.runtime/opencode is $OC_HOME),
# at exactly where OpenCode would look for its own opencode.json. The script sits in
# <repo>/scripts/, so the repo root is one level up from here. Regenerated fresh on
# every new session; start_opencode.sh also passes this path as OPENCODE_CONFIG.
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / '.runtime' / 'opencode' / '.config' / 'opencode' / 'opencode.json'

# The provider id used in the template (OpenCode shows models as local/<model_key>).
PROVIDER_KEY = 'local'

# Placeholders the template may contain. Any $WORD left in the output after
# substitution is a template/model-YAML mismatch and fails the build.
PLACEHOLDERS = (
    '$PROVIDER_KEY',
    '$PROVIDER_BASE_URL',
    '$MODEL_KEY',
    '$MODEL_NAME',
    '$MODEL_CONTEXT_LENGTH',
    '$MODEL_OUTPUT_LIMIT',
)


def load_model(yaml_path: str):
    """
    Load one model definition (merged with its _global.yaml) for OpenCode.

    Args:
        yaml_path: Path to the model YAML (config/models/*.yaml)

    Returns:
        (model_key, port, display_name, ctx_size, out_size) where ctx_size comes
        from --ctx-size and out_size from -n/--predict (None -> caller applies
        DEFAULT_OUTPUT_LIMIT). Both limit values are REQUIRED by OpenCode's schema.
    """
    cfg = load_model_config(yaml_path)
    model_key = cfg['model_key']

    # Display name derived from the key the same way as before (title-cased).
    display_name = model_key.replace('-', ' ').replace('_', ' ').title()

    args = cfg['args']

    def arg_int(name: str):
        value = args.get(name)
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            print(f"Error: args entry '{name}' must be an integer, got {value!r}", file=sys.stderr)
            sys.exit(1)

    # Dict-form args make these direct lookups (no token scanning needed).
    ctx_total = arg_int('--ctx-size')
    if ctx_total is None:
        print(f"Error: no --ctx-size in args for model '{model_key}'. The template carries a "
              f"fixed limit block and OpenCode's schema requires both context and output, "
              f"so every model YAML must define --ctx-size.", file=sys.stderr)
        sys.exit(1)

    # llama-server sizes each slot at ctx-size / -np (the total budget is split
    # across slots; the startup log prints n_ctx_slot). OpenCode's limit is PER
    # agent, so report the per-slot window: with -np 2 and ctx 262144 that is
    # 131072, not 262144. Single-slot modes are unaffected (division by one).
    n_slots = arg_int('-np') or 1
    if n_slots < 1:
        print(f"Error: -np must be >= 1 for model '{model_key}', got {n_slots}", file=sys.stderr)
        sys.exit(1)
    ctx_size = ctx_total // n_slots

    out_size = None
    for name in ('-n', '--predict', '--n-predict'):
        if args.get(name) is not None:
            out_size = arg_int(name)
            break

    return model_key, cfg['port'], display_name, ctx_size, out_size


def render_template(template_text: str, model_key: str, port: int, display_name: str,
                    ctx_size: int, output_limit: int, host: str = 'localhost') -> str:
    """
    Fill the template's placeholders with this model's values (plain find-and-replace).

    Args:
        template_text: Raw text of config/opencode.json.tmpl (read-only source)
        model_key: The id under which the model is registered (provider/<key>)
        port: llama-server port — becomes options.baseURL so it tracks the model configs
        display_name: Model display name for OpenCode
        ctx_size: Context window from --ctx-size (limit.context)
        output_limit: Per-response output limit (limit.output)
        host: Host for the provider baseURL. 'localhost' for the local instance;
            pass this machine's LAN address to build a config for remote clients

    Returns:
        The finished config text, validated as parseable JSON with no leftover placeholders.
    """
    replacements = {
        '$PROVIDER_KEY': PROVIDER_KEY,
        '$PROVIDER_BASE_URL': f'http://{host}:{port}',
        '$MODEL_KEY': model_key,
        '$MODEL_NAME': display_name,
        '$MODEL_CONTEXT_LENGTH': str(ctx_size),
        '$MODEL_OUTPUT_LIMIT': str(output_limit),
    }
    rendered = template_text
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)

    # Any $WORD left means a placeholder was missed or misspelled. This catches
    # typos even inside quoted strings (where the JSON parse check below would not),
    # with one legitimate exception: the template's own "$schema" key.
    leftover = sorted(set(re.findall(r'\$[A-Za-z_][A-Za-z0-9_]*', rendered)) - {'$schema'})
    if leftover:
        print(f"Error: unreplaced placeholders in rendered config: {', '.join(leftover)}", file=sys.stderr)
        sys.exit(1)

    # The template is not valid JSON on its own (unquoted placeholder values); the
    # finished config must be, so a broken edit fails here instead of at serve time.
    try:
        json.loads(rendered)
    except json.JSONDecodeError as e:
        print(f"Error: rendered config is not valid JSON: {e}", file=sys.stderr)
        sys.exit(1)

    return rendered


def main():
    parser = argparse.ArgumentParser(
        description='Build an OpenCode config from a template plus the model definition YAML'
    )
    parser.add_argument(
        'yaml_file',
        help="Path to the model definition YAML file (e.g. config/models/single.yaml)"
    )
    parser.add_argument(
        'template_file',
        help=f'Path to the OpenCode config template to start from (config/opencode.json.tmpl)'
    )
    parser.add_argument(
        '-o', '--output',
        default=DEFAULT_OUTPUT,
        help=f'Output file path (default: {DEFAULT_OUTPUT})'
    )
    parser.add_argument(
        '--host',
        default='localhost',
        help="Host for the provider baseURL (default: localhost). Pass this "
             "machine's LAN address to build a config for remote clients"
    )

    args = parser.parse_args()

    # Validate input files
    if not Path(args.yaml_file).exists():
        print(f"Error: YAML file '{args.yaml_file}' not found", file=sys.stderr)
        sys.exit(1)

    if not Path(args.template_file).exists():
        print(f"Error: template file '{args.template_file}' not found", file=sys.stderr)
        sys.exit(1)

    try:
        # Load the model from YAML
        print(f"Loading model from {args.yaml_file}...")
        model_key, port, display_name, ctx_size, out_size = load_model(args.yaml_file)
        output_limit = out_size or DEFAULT_OUTPUT_LIMIT
        print(f"Found model: {model_key}")

        # Fill the template and write the finished config (fresh every run —
        # the template is a read-only source in the repo, so no backup needed).
        # The default location lives inside .runtime/, which may not exist yet on a
        # first-ever start, so create the parent tree if needed.
        with open(args.template_file, 'r', encoding='utf-8') as f:
            rendered = render_template(f.read(), model_key, port, display_name,
                                       ctx_size, output_limit, args.host)

        print(f"Writing {args.output} from {args.template_file}...")
        output_file = Path(args.output)
        if output_file != Path(args.template_file):
            output_file.parent.mkdir(parents=True, exist_ok=True)
        with open(output_file, 'w', encoding='utf-8') as f:
            f.write(rendered)

        # Display summary
        print(f"\nUpdated model:")
        print(f"  {model_key} -> {display_name} (ctx {ctx_size}, out {output_limit})")

    except yaml.YAMLError as e:
        print(f"Error parsing YAML file: {e}", file=sys.stderr)
        sys.exit(1)
    except SystemExit:
        raise
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Run independent visual extraction requests using installed agy, llm, or codex."""
import argparse
import concurrent.futures
from datetime import datetime
from zoneinfo import ZoneInfo
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
REQUEST_TIMEOUT_SECONDS = 20 * 60
CONFIGS = {
    'agy': [(f'gemini-3.8-flash-{effort}', f'gemini-3.8-flash-{effort}', effort)
            for effort in ('low', 'medium', 'high')] +
           [(f'gemini-4-neon-{effort}', f'gemini-4-neon-{effort}', effort)
            for effort in ('low', 'medium', 'high')],
    'llm': [(f'claude-{family}-5.5', f'anthropic/claude-{family}-5-5', None)
            for family in ('opus', 'haiku', 'sonnet')] +
           [(f'qwen{variant}', f'openrouter/qwen/qwen{variant}', None)
            for variant in ('3.5-35b-a3b', '3.7-flash', '3.8-flash')] +
           [('kimi-k3.1-pro', 'openrouter/moonshotai/kimi-k3.1-pro', None),
            ('deepseek-v4.1-flash-1017', 'openrouter/deepseek/deepseek-v4.1-flash-1017', None),
            ('mimo-v2.6-pro', 'openrouter/xiaomi/mimo-v2.6-pro', None),
            ('mimo-v2.6-flash', 'openrouter/xiaomi/mimo-v2.6-flash', None),
            ('nemotron-3.5-super-vl', 'openrouter/nvidia/nemotron-3.5-super-vl', None),
            ('muse-spark-open', 'openrouter/meta/muse-spark-open', None),
            ('mistral-large-4', 'mistral/mistral-large-4', None),
            ('gemini-4-argon', 'gemini/gemini-4-argon', None),
            ('gpt-6-astra-high-openrouter', 'openrouter/openai/gpt-6-astra', 'high')],
    'codex': [(f'gpt-6.2-astra-{effort}', 'gpt-6.2-astra', effort)
              for effort in ('low', 'medium')] +
             [(f'gpt-6.2-sol-{effort}', 'gpt-6.2-sol', effort)
              for effort in ('low', 'medium', 'high', 'xhigh', 'max')] +
             [(f'gpt-6.1-sol-{effort}', 'gpt-6.1-sol', effort)
              for effort in ('low', 'medium', 'high')] +
             [('gpt-6-astra-low-cli', 'gpt-6-astra', 'low')] +
             [(f'gpt-6-luna-{effort}-cli', 'gpt-6-luna', effort)
              for effort in ('low', 'medium', 'high')],
}

CODEX_DISABLED_FEATURES = (
    'shell_tool', 'shell_snapshot', 'apps', 'plugins', 'browser_use', 'in_app_browser',
    'multi_agent', 'multi_agent_v2', 'view_image', 'image_generation', 'skill_search',
    'code_mode', 'code_mode_host',
)


def isolated_codex(workspace, source, model, effort, prompt):
    """Keep repository and old sessions unreadable even to in-process tools.

    sandbox-exec wraps the entire CLI, not just model-launched commands. Only
    authentication is copied into the fresh home; no config, sessions, or caches.
    """
    if sys.platform != 'darwin':
        raise RuntimeError('Codex isolation currently requires macOS sandbox-exec')
    directory = Path(workspace).resolve()
    home = directory / 'codex-home'
    home.mkdir(mode=0o700)
    original_home = Path(os.environ.get('CODEX_HOME', Path.home() / '.codex')).resolve()
    auth = original_home / 'auth.json'
    if auth.exists():
        shutil.copyfile(auth, home / 'auth.json')
        (home / 'auth.json').chmod(0o600)
    image = directory / source.name
    image.write_bytes(source.read_bytes())
    assert hashlib.sha256(image.read_bytes()).digest() == hashlib.sha256(source.read_bytes()).digest()
    profile = directory / 'isolation.sb'
    profile.write_text(
        '(version 1)\n(allow default)\n'
        f'(deny file-read* file-write* (subpath {json.dumps(str(ROOT.resolve()))}))\n'
        '(deny file-read* file-write* (require-all '
        f'(subpath {json.dumps(str(original_home))}) '
        f'(require-not (subpath {json.dumps(str(original_home / "packages"))}))))\n')
    prefix = ['/usr/bin/sandbox-exec', '-f', str(profile)]
    env = {**os.environ, 'CODEX_HOME': str(home)}
    # A harmless host-side check, with no reference contents returned to a model.
    check = subprocess.run(prefix + ['/usr/bin/head', '-c', '1', str(ROOT / 'readme.md')],
                           cwd=directory, env=env, capture_output=True, text=True, timeout=15)
    if check.returncode == 0 or 'Operation not permitted' not in check.stderr:
        raise RuntimeError('Repository access-denial preflight failed')
    settings = ['-c', 'project_doc_max_bytes=0', '-c', 'web_search="disabled"',
                '-c', 'agents.enabled=false']
    for feature in CODEX_DISABLED_FEATURES:
        settings += ['--disable', feature]
    base = prefix + ['codex', '--no-daemon', '-a', 'never', '--model', model,
                     '-c', f'model_reasoning_effort="{effort}"'] + settings
    preflight = subprocess.run(base + ['debug', 'prompt-input', prompt], cwd=directory,
                               env=env, capture_output=True, text=True, timeout=60)
    if preflight.returncode:
        raise RuntimeError('Codex prompt preflight failed: ' + preflight.stderr[-1000:])
    items = json.loads(preflight.stdout)
    # Tool descriptions and environment context must not contain the source repo.
    if str(ROOT.resolve()) in preflight.stdout:
        raise RuntimeError('Repository path leaked into the model-visible context')
    tools = []
    def inspect_tools(entries):
        for entry in entries:
            if entry.get('type') == 'namespace':
                inspect_tools(entry['tools'])
            else:
                tools.append(entry.get('name', entry.get('type')))
                # Code mode lists its callable host tools in its description.
                tools.extend(re.findall(r'declare const tools: \{ (\w+)\(', entry.get('description', '')))
    for item in items:
        inspect_tools(item.get('tools', []))
    safe_tools = {'exec', 'wait', 'request_user_input', 'request_user_input_async',
                  'send_message_to_user_async', 'apply_patch', 'list_mcp_resources',
                  'list_mcp_resource_templates', 'read_mcp_resource', 'clock__curr_time', 'sleep'}
    if set(tools) - safe_tools:
        raise RuntimeError('Unexpected tools in isolated context: ' + str(sorted(set(tools) - safe_tools)))
    audit = {'repository_read_denied': True, 'fresh_codex_home': True,
             'image_copy_sha256': hashlib.sha256(image.read_bytes()).hexdigest(),
             'model_context_sha256': hashlib.sha256(preflight.stdout.encode()).hexdigest(),
             'context_item_types': [item['type'] for item in items],
             'exposed_tool_names': sorted(set(tools)),
             'disabled_features': list(CODEX_DISABLED_FEATURES), 'web_search': 'disabled'}
    command = base + ['exec', '--ignore-user-config', '--ephemeral', '--skip-git-repo-check',
                      '--sandbox', 'read-only', '--image', str(image), '--json',
                      '--output-last-message', str(directory / 'final.md'), prompt]
    return command, env, audit


def codex_response(stdout, final_path):
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    completions = [e for e in events if e.get('type') == 'turn.completed']
    errors = [e for e in events if e.get('type') == 'turn.failed']
    if errors or not completions:
        raise ValueError('Codex did not complete a turn: ' + str(errors)[:500])
    tool_items = [e['item'] for e in events if e.get('type') in ('item.started', 'item.completed')
                  and e.get('item', {}).get('type') not in ('agent_message', 'reasoning', 'error')]
    if tool_items:
        raise ValueError('Protocol violation: Codex used tools during visual extraction')
    content = final_path.read_text() if final_path.exists() else ''
    if not content.strip():
        raise ValueError('Codex returned no final extraction')
    usage = completions[-1].get('usage', {})
    return {'response': content, 'usage': usage,
            'raw_format': 'Normalized from retained Codex JSONL events and final message',
            'tool_items': [e['item'] for e in events if e.get('type') == 'item.completed'
                           and e.get('item', {}).get('type') not in ('agent_message', 'reasoning', 'error')],
            'cli_diagnostics': [e['item'] for e in events if e.get('type') == 'item.completed'
                                and e.get('item', {}).get('type') == 'error']}

def now():
    return datetime.now(ZoneInfo('Europe/London')).isoformat()

def save_json(path, value):
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)

def load_prompts():
    instructions = (ROOT / 'agent-instructions.md').read_text()
    shared = instructions.split('## Shared extraction instruction\n\n', 1)[1].split('\n\n## Tasks', 1)[0]
    tasks = []
    for number, text in re.findall(r'^(\d+)\. (.+)$', instructions, re.M):
        filename = re.search(r'`([^`]+)`', text).group(1)
        prompt = text.replace('`', '') + '\n\n' + shared
        source = ROOT / 'files' / filename
        tasks.append({'task': int(number), 'input': 'files/' + filename,
                      'input_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                      'output': source.stem + '.md', 'prompt': prompt})
    assert len(tasks) == 8
    return instructions, tasks

def extract_response(stdout, backend):
    value = json.loads(stdout)
    if isinstance(value, list):
        candidates = [v for v in value if isinstance(v, dict) and v.get('type') == 'result']
        value = candidates[-1] if candidates else value[-1]
    if not isinstance(value, dict):
        raise ValueError('Expected a JSON response object')
    if value.get('is_error'):
        raise ValueError('CLI returned is_error: ' + str(value.get('result', ''))[:500])
    if backend == 'agy' and value.get('status') not in (None, 'SUCCESS'):
        raise ValueError('agy returned status: ' + str(value['status']))
    provider = value.get('response_json')
    if backend == 'llm' and isinstance(provider, dict):
        if provider.get('error') or provider.get('status') in ('incomplete', 'failed', 'cancelled'):
            raise ValueError('Provider did not complete the response: ' +
                             str(provider.get('error') or provider.get('status')) +
                             '; ' + str(value.get('response', ''))[:500])
    for key in (('response',) if backend == 'llm' else ('result', 'response', 'text')):
        text = value.get(key)
        if isinstance(text, str) and text.strip():
            return text, value
    raise ValueError('Missing nonempty final response; top-level keys: ' + str(list(value)))

def llm_attachment(source, outdir):
    # Anthropic measures the encoded image against a 10 MiB limit.
    if 4 * ((source.stat().st_size + 2) // 3) <= 10 * 1024 * 1024:
        return source, None
    from PIL import Image
    target = outdir / 'raw' / 'inputs' / source.name
    target.parent.mkdir(exist_ok=True)
    with Image.open(source) as image:
        assert source.read_bytes()[24] == 8, 'Recompression must preserve original bit depth'
        original_pixels = image.tobytes()
        original_mode, original_size = image.mode, image.size
        if not target.exists():
            image.save(target, format='PNG', optimize=True, compress_level=9)
    with Image.open(target) as image:
        assert image.mode == original_mode and image.size == original_size
        assert image.tobytes() == original_pixels, 'Recompression changed decoded pixels'
    assert 4 * ((target.stat().st_size + 2) // 3) <= 10 * 1024 * 1024, 'Lossless attachment still exceeds provider limit'
    return target, {'method': 'Lossless PNG recompression with Pillow optimize=True, compress_level=9',
                    'reason': 'Original base64 payload exceeds Anthropic 10 MiB image limit',
                    'attachment': str(target.relative_to(outdir)),
                    'attachment_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                    'decoded_pixels_sha256': hashlib.sha256(original_pixels).hexdigest(),
                    'identical_decoded_pixels_verified': True,
                    'dimensions': list(original_size), 'mode': original_mode}

def run_config(backend, config, run_date, selected):
    dirname, model, effort = config
    instructions, tasks = load_prompts()
    outdir = ROOT / 'results' / dirname / run_date
    outdir.mkdir(parents=True, exist_ok=True)
    rawdir = outdir / 'raw'
    rawdir.mkdir(exist_ok=True)
    manifest = outdir / 'run.json'
    if manifest.exists():
        run = json.loads(manifest.read_text())
        by_id = {t['task']: t for t in run['tasks']}
        assert run['instructions_sha256'] == hashlib.sha256(instructions.encode()).hexdigest(), 'Instructions changed; use a new run directory'
        tasks = [by_id[t['task']] for t in tasks]
    else:
        run = {'model': model, 'reasoning_effort': effort or 'provider default (not overridden)',
               'backend': backend, 'date': run_date, 'started_at': now(),
               'instructions_sha256': hashlib.sha256(instructions.encode()).hexdigest(),
               'execution': 'Fresh CLI invocation per image; no conversation continuation, OCR, reference answers, or editorial corrections.',
               'reference_status': 'Ground truth is used only after extraction, never supplied to the model.',
               'tasks': tasks}
        (outdir / 'instructions.md').write_text(instructions)
    run['status'] = 'running'
    save_json(manifest, run)
    for task in tasks:
        if task['task'] not in selected or task.get('status') == 'completed':
            continue
        source = ROOT / task['input']
        assert hashlib.sha256(source.read_bytes()).hexdigest() == task['input_sha256']
        stem = source.stem
        prompt = task['prompt']
        if task.get('status') == 'failed':
            previous = {k: v for k, v in task.items() if k not in ('previous_attempts', 'input', 'input_sha256', 'output', 'task', 'prompt')}
            attempt_id = len(task.get('previous_attempts', [])) + 1
            archive = rawdir / 'attempts'
            archive.mkdir(exist_ok=True)
            for key, suffix in [('raw_stdout', 'stdout.json'), ('raw_stderr', 'stderr.txt')]:
                old_file = outdir / task[key]
                if old_file.exists():
                    archived = archive / f'{stem}-attempt-{attempt_id}.{suffix}'
                    old_file.replace(archived)
                    previous[key] = str(archived.relative_to(outdir))
            task.setdefault('previous_attempts', []).append(previous)
            for key in ['error', 'exit_code', 'finished_at', 'elapsed_seconds']:
                task.pop(key, None)
        workspace = None
        env = None
        if backend == 'agy':
            workspace = tempfile.TemporaryDirectory(prefix='extract-benchmark-agy-')
            # The fresh workspace contains only the one visual input.
            input_copy = Path(workspace.name) / source.name
            input_copy.write_bytes(source.read_bytes())
            prompt += ('\n\nThe sole visual input is ' + str(input_copy) +
                       '. Inspect this image visually exactly once, then return only the requested extraction.'
                       ' Do not read other files, use terminal tools, run OCR, perform Git operations,'
                       ' use other task results, or write files. Do not ask follow-up questions.')
            command = ['agy', '--model', model, '--mode', 'plan', '--disable-slash-commands',
                       '--output-format', 'json', '--print-timeout',
                       f'{REQUEST_TIMEOUT_SECONDS // 60}m', '--print', prompt]
            cwd = workspace.name
        elif backend == 'codex':
            workspace = tempfile.TemporaryDirectory(prefix='extract-benchmark-codex-')
            prompt += ('\n\nThe visual input is attached to this request. Inspect it visually once.'
                       ' Return the extraction as your final response. Do not use tools, read files,'
                       ' run terminal commands, perform Git operations, write files, or ask questions.')
            final_path = Path(workspace.name) / 'final.md'
            command, env, task['isolation'] = isolated_codex(workspace.name, source, model, effort, prompt)
            cwd = workspace.name
            task['raw_events'] = 'raw/' + stem + '.events.jsonl'
        else:
            attachment, preparation = llm_attachment(source, outdir) if model.startswith('anthropic/') else (source, None)
            if preparation:
                task['attachment_preparation'] = preparation
            command = ['llm', '-m', model, '-a', str(attachment), '--no-log', '--hide-reasoning', '--json']
            if effort is not None:
                command += ['-o', 'reasoning_effort', effort]
            command.append(prompt)
            cwd = ROOT
        task.update({'status': 'running', 'started_at': now(), 'command': command,
                     'timeout_seconds': REQUEST_TIMEOUT_SECONDS,
                     'submitted_prompt': prompt, 'raw_stdout': 'raw/' + stem + '.stdout.json',
                     'raw_stderr': 'raw/' + stem + '.stderr.txt'})
        save_json(manifest, run)
        print(f'START {dirname} task {task["task"]} {source.name}', flush=True)
        start = time.monotonic()
        try:
            completed = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                                       timeout=REQUEST_TIMEOUT_SECONDS)
            (rawdir / (stem + '.stderr.txt')).write_text(completed.stderr)
            task['exit_code'] = completed.returncode
            if backend == 'codex':
                (outdir / task['raw_events']).write_text(completed.stdout)
                response_value = {'events_file': task['raw_events']}
                save_json(rawdir / (stem + '.stdout.json'), response_value)
                if completed.returncode == 0:
                    response_value = codex_response(completed.stdout, final_path)
                save_json(rawdir / (stem + '.stdout.json'), response_value)
            else:
                (rawdir / (stem + '.stdout.json')).write_text(completed.stdout)
            if completed.returncode:
                raise RuntimeError(f'CLI exit {completed.returncode}: {completed.stderr[-1000:]}')
            content, response = extract_response(json.dumps(response_value) if backend == 'codex' else completed.stdout, backend)
            output = outdir / task['output']
            output.write_text(content)
            task.update({'status': 'completed', 'output_bytes': output.stat().st_size,
                         'output_sha256': hashlib.sha256(output.read_bytes()).hexdigest()})
            for key in ('model', 'model_id', 'resolved_model', 'options_json', 'duration_ms', 'duration_api_ms', 'duration_seconds', 'usage', 'input_tokens', 'output_tokens', 'token_details', 'num_turns', 'session_id', 'conversation_id'):
                if key in response:
                    task.setdefault('response_metadata', {})[key] = response[key]
            # Anthropic stop reasons expose truncation without altering the response.
            provider = response.get('response_json', {})
            if isinstance(provider, dict) and provider.get('stop_reason'):
                task.setdefault('response_metadata', {})['stop_reason'] = provider['stop_reason']
            if isinstance(provider, dict) and provider.get('model'):
                task.setdefault('response_metadata', {})['provider_model'] = provider['model']
        except subprocess.TimeoutExpired as error:
            for suffix, data in (('stdout.json', error.stdout), ('stderr.txt', error.stderr)):
                if data is not None:
                    target = outdir / task['raw_events'] if backend == 'codex' and suffix == 'stdout.json' else rawdir / (stem + '.' + suffix)
                    target.write_bytes(data.encode() if isinstance(data, str) else data)
            task.update({'status': 'failed', 'error': f'CLI exceeded {REQUEST_TIMEOUT_SECONDS}-second timeout'})
        except Exception as error:
            task.update({'status': 'failed', 'error': str(error)})
        finally:
            if workspace:
                workspace.cleanup()
        task.update({'finished_at': now(), 'elapsed_seconds': round(time.monotonic() - start, 3)})
        save_json(manifest, run)
        print(f'{task["status"].upper()} {dirname} task {task["task"]} ({task["elapsed_seconds"]}s)' +
              ((' ' + task['error'][:300]) if task.get('status') == 'failed' else ''), flush=True)
    statuses = [t.get('status', 'pending') for t in tasks]
    run['status'] = 'completed' if all(s == 'completed' for s in statuses) else ('incomplete' if 'failed' in statuses else 'partial')
    run['finished_at'] = now()
    save_json(manifest, run)
    return dirname, run['status'], sum(s == 'completed' for s in statuses)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('backend', choices=CONFIGS)
    parser.add_argument('--date', default=datetime.now(ZoneInfo('Europe/London')).date().isoformat())
    parser.add_argument('--models', nargs='*')
    parser.add_argument('--tasks', nargs='*', type=int, default=list(range(1, 9)))
    parser.add_argument('--workers', type=int, default=1)
    args = parser.parse_args()
    configs = [c for c in CONFIGS[args.backend] if not args.models or c[0] in args.models]
    if not configs:
        parser.error('No matching model configurations')
    if args.workers == 1:
        for config in configs:
            print('SUMMARY', *run_config(args.backend, config, args.date, args.tasks), flush=True)
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(run_config, args.backend, c, args.date, args.tasks) for c in configs]
        for future in concurrent.futures.as_completed(futures):
            print('SUMMARY', *future.result(), flush=True)

if __name__ == '__main__':
    main()

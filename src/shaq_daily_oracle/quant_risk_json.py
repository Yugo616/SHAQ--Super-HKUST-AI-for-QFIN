"""Standalone standard-library-only inference for a frozen pre-open risk model."""
import argparse
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import struct


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('Finite numeric input is required; missing values cannot be filled')
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError('Numeric input exceeds finite range') from exc
    if not math.isfinite(result):
        raise ValueError('Finite numeric input is required; missing values cannot be filled')
    return result


def _float32(value):
    try:
        result = struct.unpack('=f', struct.pack('=f', value))[0]
    except OverflowError as exc:
        raise ValueError('Feature exceeds float32 range') from exc
    return _finite(result)


def _leaf(node, features):
    while 'leaf_value' not in node:
        node = node['left_child'] if features[node['split_feature']] <= float(node['threshold']) else node['right_child']
    return float(node['leaf_value'])


def _validate_tree(node, feature_count):
    pending = [node]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            raise ValueError('Every tree node must be an object')
        if 'leaf_value' in node:
            _finite(node['leaf_value'])
            if any(key in node for key in ('left_child', 'right_child', 'split_feature')):
                raise ValueError('A leaf cannot also contain a split')
            continue
        if node.get('decision_type') != '<=' or node.get('missing_type') not in ('None', 'NaN'):
            raise ValueError('Only continuous, finite-input tree splits are supported')
        index = node.get('split_feature')
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < feature_count:
            raise ValueError('Tree feature index is invalid')
        _finite(node.get('threshold'))
        pending.extend((node.get('left_child'), node.get('right_child')))


def validate_model(model):
    if not isinstance(model, dict):
        raise ValueError('Frozen model must be an object')
    unsigned = {key:value for key,value in model.items() if key != 'model_sha256'}
    encoded = json.dumps(unsigned, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    if hashlib.sha256(encoded).hexdigest() != model.get('model_sha256'):
        raise ValueError('Frozen model hash does not match its content')
    transform = model.get('transform')
    if (type(model.get('schema_version')) is not int or model['schema_version'] != 1
            or not isinstance(transform, dict) or transform.get('output_dtype') != 'float32'):
        raise ValueError('Unsupported inference model schema')
    names = model.get('feature_order', [])
    if (not isinstance(names, list) or not names or not all(isinstance(name, str) and name for name in names)
            or len(set(names)) != len(names)):
        raise ValueError('Feature order must contain unique feature names')
    if any(not isinstance(transform.get(key), list) or len(transform[key]) != len(names)
           for key in ('low','high','center','scale')):
        raise ValueError('Preprocessing dimensions do not match feature order')
    for values in zip(*(transform[key] for key in ('low','high','center','scale'))):
        lower, upper, center, scale = map(_finite, values)
        if lower > upper or scale <= 0:
            raise ValueError('Invalid frozen feature transform')
    if (model.get('average_output', False) is not False
            or type(model.get('num_tree_per_iteration', 1)) is not int
            or model.get('num_tree_per_iteration', 1) != 1):
        raise ValueError('Only a single-output summed tree model is supported')
    trees = model.get('tree_info')
    if not isinstance(trees, list) or not trees or _finite(model.get('tail_calibration')) <= 0:
        raise ValueError('Missing trees or invalid fixed calibration')
    for tree in trees:
        if not isinstance(tree, dict):
            raise ValueError('Every tree must be an object')
        _validate_tree(tree.get('tree_structure'), len(names))
    contract = model.get('input_contract')
    required = contract.get('minimum_completed_history_sessions') if isinstance(contract, dict) else None
    if isinstance(required, bool) or not isinstance(required, int) or required <= 0:
        raise ValueError('Minimum completed-session history must be a positive integer')
    if not 0 < _finite(model.get('tail_probability')) < 1:
        raise ValueError('Tail probability must be strictly between zero and one')
    try:
        date.fromisoformat(model.get('fit_last_date'))
    except (TypeError, ValueError) as exc:
        raise ValueError('Frozen fit cutoff must be a valid date') from exc
    return model


def predict_risk(model, inputs):
    validate_model(model)
    return _predict_validated(model, inputs)


def _predict_validated(model, inputs):
    if not isinstance(inputs, dict):
        raise ValueError('Risk inputs must be an object')
    forecast = date.fromisoformat(inputs['forecast_date'])
    if forecast <= date.fromisoformat(model['fit_last_date']):
        raise ValueError('Forecast date must be later than the frozen fit cutoff')
    completed = inputs.get('completed_history_sessions')
    required = model['input_contract']['minimum_completed_history_sessions']
    if isinstance(completed, bool) or not isinstance(completed, int) or completed < required:
        raise ValueError('Insufficient completed-session history for this model')
    if inputs.get('history_has_missing_sessions') is not False:
        raise ValueError('Complete consecutive exchange-session history must be verified by the caller')
    latest = date.fromisoformat(inputs['latest_completed_session_date'])
    expected_previous = date.fromisoformat(inputs['expected_previous_session_date'])
    if latest >= forecast or latest != expected_previous:
        raise ValueError('Historical inputs do not end at the preceding completed exchange session')
    values = inputs.get('features', {})
    if not isinstance(values, dict) or set(values) != set(model['feature_order']):
        raise ValueError('Exact frozen feature names are required; no missing-value substitution is allowed')
    transform, features = model['transform'], []
    for index, name in enumerate(model['feature_order']):
        value = _finite(values[name])
        lower, upper, center, scale = [_finite(transform[key][index]) for key in ('low','high','center','scale')]
        features.append(_float32((min(upper, max(lower, value)) - center) / scale))
    prediction = 0.0
    # Preserve LightGBM's tree order and sequential double-precision additions.
    # leaf_value already includes each tree's shrinkage; do not multiply it twice.
    for tree in model['tree_info']:
        prediction += _leaf(tree['tree_structure'], features)
    calibrated = prediction * model['tail_calibration']
    sigma = _finite(inputs['sigma'])
    if sigma <= 0 or not math.isfinite(calibrated) or calibrated <= 0:
        raise ValueError('Risk scale and predicted quantile must be positive')
    return dict(forecast_date=inputs['forecast_date'], model_sha256=model['model_sha256'],
                fit_last_date=model['fit_last_date'], tail_probability=model['tail_probability'],
                tail_quantile_standardized=calibrated, absolute_return_quantile=_finite(calibrated*sigma),
                history_validation='caller_attested_precomputed_features',
                interpretation='Quantile of absolute same-session open-to-close return; not directional alpha or guaranteed coverage.')


def _predict_line(model, line, row_index):
    result = dict(status='unavailable', row_index=row_index)
    try:
        text = line.decode('utf-8')
    except UnicodeDecodeError:
        return dict(result, reason='invalid_encoding')
    try:
        record = json.loads(text)
    except (ValueError, RecursionError):
        return dict(result, reason='invalid_json')
    if isinstance(record, dict):
        for key in ('symbol', 'request_id', 'candidate_id', 'forecast_id'):
            if isinstance(record.get(key), str):
                result[key] = record[key]
    try:
        inputs = record.get('inputs', record) if isinstance(record, dict) else record
        prediction = _predict_validated(model, inputs)
    except (KeyError, TypeError, ValueError, OverflowError):
        return dict(result, reason='invalid_input')
    return dict(result, **prediction, status='available')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True, help='JSONL feature inputs; each row may wrap inputs in an inputs key')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    model = validate_model(json.loads(args.model.read_text(encoding='utf-8')))
    lines = []
    with args.inputs.open('rb') as handle:
        for row_index, line in enumerate(handle, 1):
            if line.strip():
                # ASCII JSON escapes preserve Unicode identities on non-UTF-8 terminals.
                lines.append(json.dumps(_predict_line(model, line, row_index), ensure_ascii=True))
    output = '\n'.join(lines) + ('\n' if lines else '')
    if args.output:
        try:
            with args.output.open('x', encoding='utf-8') as handle:handle.write(output)
        except FileExistsError:
            if args.output.read_text(encoding='utf-8')!=output:
                raise ValueError('Risk outputs are immutable; choose a new output path')
    else:
        print(output, end='')


if __name__ == '__main__':
    main()

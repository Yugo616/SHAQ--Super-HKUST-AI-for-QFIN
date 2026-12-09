"""Standalone standard-library-only inference for a frozen pre-open risk model."""
import argparse
from datetime import date
import hashlib
import json
import math
from pathlib import Path
import struct


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('Finite numeric input is required; missing values cannot be filled')
    return float(value)


def _float32(value):
    try:
        result = struct.unpack('=f', struct.pack('=f', value))[0]
    except OverflowError as exc:
        raise ValueError('Feature exceeds float32 range') from exc
    return _finite(result)


def _leaf(node, features):
    while 'leaf_value' not in node:
        if node.get('decision_type') != '<=' or node.get('missing_type') not in ('None', 'NaN'):
            raise ValueError('Only continuous, finite-input tree splits are supported')
        index = node.get('split_feature')
        if not isinstance(index, int) or not 0 <= index < len(features):
            raise ValueError('Tree feature index is invalid')
        node = node['left_child'] if features[index] <= _finite(node['threshold']) else node['right_child']
    return _finite(node['leaf_value'])


def validate_model(model):
    unsigned = {key:value for key,value in model.items() if key != 'model_sha256'}
    encoded = json.dumps(unsigned, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    if hashlib.sha256(encoded).hexdigest() != model.get('model_sha256'):
        raise ValueError('Frozen model hash does not match its content')
    if model.get('schema_version') != 1 or model.get('transform', {}).get('output_dtype') != 'float32':
        raise ValueError('Unsupported inference model schema')
    names = model.get('feature_order', [])
    if not names or len(set(names)) != len(names):
        raise ValueError('Feature order must contain unique feature names')
    transform = model['transform']
    if any(len(transform[key]) != len(names) for key in ('low','high','center','scale')):
        raise ValueError('Preprocessing dimensions do not match feature order')
    if model.get('average_output', False) or model.get('num_tree_per_iteration', 1) != 1:
        raise ValueError('Only a single-output summed tree model is supported')
    if not model.get('tree_info') or _finite(model['tail_calibration']) <= 0:
        raise ValueError('Missing trees or invalid fixed calibration')
    return model


def predict_risk(model, inputs):
    validate_model(model)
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
    if set(values) != set(model['feature_order']):
        raise ValueError('Exact frozen feature names are required; no missing-value substitution is allowed')
    transform, features = model['transform'], []
    for index, name in enumerate(model['feature_order']):
        value = _finite(values[name])
        lower, upper, center, scale = [_finite(transform[key][index]) for key in ('low','high','center','scale')]
        if lower > upper or scale <= 0:
            raise ValueError('Invalid frozen feature transform')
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
                tail_quantile_standardized=calibrated, absolute_return_quantile=calibrated*sigma,
                history_validation='caller_attested_precomputed_features',
                interpretation='Quantile of absolute same-session open-to-close return; not directional alpha or guaranteed coverage.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True, help='JSONL feature inputs; each row may wrap inputs in an inputs key')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    model = validate_model(json.loads(args.model.read_text(encoding='utf-8')))
    lines = []
    with args.inputs.open(encoding='utf-8') as handle:
        for line in handle:
            if line.strip():
                record = json.loads(line)
                lines.append(json.dumps(predict_risk(model, record.get('inputs', record)), ensure_ascii=False))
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

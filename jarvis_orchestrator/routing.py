"""Deterministic execution modes using operator choices or reported models.

Modes limit effort and work; they are not a price list or an account-quota
prediction. We never infer a model's price or capabilities from its name.
"""
from __future__ import annotations

from .models import DEFAULT_LIMITS


EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh')
ROLES = ('implementer', 'reviewer', 'researcher', 'planner')
_EFFORT = {
    'economy': {'implementer': 'low', 'reviewer': 'medium', 'researcher': 'low', 'planner': 'medium'},
    'balanced': {'implementer': 'medium', 'reviewer': 'high', 'researcher': 'low', 'planner': 'high'},
    'quality': {'implementer': 'high', 'reviewer': 'high', 'researcher': 'medium', 'planner': 'high'},
}
_LIMITS = {
    'economy': {'max_concurrency': 1, 'max_attempts': 4, 'max_total_tokens': 50_000},
    'balanced': {'max_concurrency': 2, 'max_attempts': 8, 'max_total_tokens': 100_000},
    'quality': {'max_concurrency': 3, 'max_attempts': 12, 'max_total_tokens': 200_000},
}


def _model_name(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or '\x00' in value:
        raise ValueError('Model identifiers must be nonempty strings of at most 200 characters')
    if any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise ValueError('Model identifiers must contain valid printable Unicode')
    return value


def _capabilities(available_models):
    if available_models is None:
        return {}, None, []
    if not isinstance(available_models, list) or len(available_models) > 512:
        raise ValueError('available_models must be a model/list array of at most 512 entries')
    capabilities, defaults, warnings = {}, [], []
    for entry in available_models:
        if not isinstance(entry, dict):
            raise ValueError('Each available model must be an object from model/list')
        name = _model_name(entry.get('model') or entry.get('id'))
        raw = entry.get('supportedReasoningEfforts', entry.get('supported_reasoning_efforts'))
        supported = None
        if raw is not None:
            if not isinstance(raw, list) or len(raw) > 32:
                raise ValueError(f'Invalid reasoning efforts for model {name}')
            found = []
            for item in raw:
                value = (item.get('reasoningEffort', item.get('reasoning_effort'))
                         if isinstance(item, dict) else item)
                if value in EFFORTS:
                    found.append(value)
            supported = tuple(effort for effort in EFFORTS if effort in found)
            if not supported:
                warnings.append(f'Model {name} reports no reasoning effort supported by this Jarvis version')
        default = entry.get('defaultReasoningEffort', entry.get('default_reasoning_effort'))
        if default not in EFFORTS:
            default = None
        if name in capabilities:
            raise ValueError(f'Duplicate model capability: {name}')
        capabilities[name] = {'supported': supported, 'default': default}
        if entry.get('isDefault', entry.get('is_default')) is True:
            defaults.append(name)
    if len(defaults) > 1:
        raise ValueError('Model capabilities contain more than one default model')
    if not defaults:
        warnings.append('No default model was reported; workers use the Codex CLI default unless an operator mapping selects one (user model configuration is ignored)')
    return capabilities, defaults[0] if defaults else None, warnings


def describe_routing(mode='balanced', *, available_models=None, model_mapping=None):
    """Return roles, bounded mode defaults, and the limits of our knowledge.

    ``model_mapping`` is an optional trusted flat map. Role keys override the
    selected mode key, which overrides ``default``. Values are model IDs or
    ``None`` (use the reported default or the Codex CLI default). A capability list, when
    supplied, is authoritative: explicit IDs absent from it are rejected.
    """
    if not isinstance(mode, str) or mode not in _EFFORT:
        raise ValueError('mode must be economy, balanced or quality')
    mapping = {} if model_mapping is None else model_mapping
    if not isinstance(mapping, dict) or set(mapping) - (set(ROLES) | set(_EFFORT) | {'default'}):
        raise ValueError('model_mapping supports only default, mode names and role names')
    for value in mapping.values():
        if value is not None:
            _model_name(value)
    capabilities, default, warnings = _capabilities(available_models)
    roles = {}
    for role in ROLES:
        explicit = mapping.get(role, mapping.get(mode, mapping.get('default')))
        if explicit is not None and available_models is not None and explicit not in capabilities:
            raise ValueError(f'Operator model {explicit} was not reported by model/list')
        selected = explicit if explicit is not None else default
        desired = _EFFORT[mode][role]
        effort = desired
        capability = capabilities.get(selected)
        if capability is not None:
            supported = capability['supported']
            if supported == ():
                raise ValueError(f'Model {selected} has no compatible reasoning effort')
            if supported is not None and desired not in supported:
                lower = [value for value in supported if EFFORTS.index(value) <= EFFORTS.index(desired)]
                effort = lower[-1] if lower else supported[0]
                warnings.append(f'{role}: requested {desired} effort adjusted to supported {effort} for {selected}')
            elif supported is None:
                warnings.append(f'{role}: reasoning-effort support was not reported for {selected}')
        roles[role] = {'model': selected, 'reasoning_effort': effort}
    if available_models is None:
        warnings.append('Model capabilities have not been probed; workers use the Codex CLI default or an explicit operator mapping (user model configuration is ignored)')
    warnings.append('Mode budgets are local execution limits; account quota and actual model prices are unknown')
    return {'mode': mode, 'roles': roles, 'limits': dict(DEFAULT_LIMITS, **_LIMITS[mode]),
            'capabilities_known': available_models is not None,
            'quota_known': False, 'warnings': list(dict.fromkeys(warnings))}


def route_roles(mode='balanced', *, available_models=None, model_mapping=None):
    """Return workflow-compatible roles without probing the network or account."""
    return describe_routing(mode, available_models=available_models,
                            model_mapping=model_mapping)['roles']

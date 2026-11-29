from __future__ import annotations

import unittest

from jarvis_orchestrator.routing import describe_routing, route_roles


def model(name, efforts=('low', 'medium', 'high'), *, default=False):
    return {'id': 'opaque-' + name, 'model': name, 'isDefault': default,
            'supportedReasoningEfforts': [{'reasoningEffort': effort} for effort in efforts],
            'defaultReasoningEffort': 'medium'}


class RoutingTests(unittest.TestCase):
    def test_without_capabilities_uses_no_invented_model_or_quota(self):
        result = describe_routing()
        self.assertFalse(result['capabilities_known'])
        self.assertFalse(result['quota_known'])
        self.assertTrue(all(role['model'] is None for role in result['roles'].values()))
        self.assertEqual(result['roles']['implementer']['reasoning_effort'], 'medium')
        self.assertIn('quota', ' '.join(result['warnings']))

    def test_modes_bound_work_without_claiming_model_prices(self):
        economy, balanced, quality = [describe_routing(mode) for mode in ('economy', 'balanced', 'quality')]
        self.assertLess(economy['limits']['max_total_tokens'], balanced['limits']['max_total_tokens'])
        self.assertLess(balanced['limits']['max_attempts'], quality['limits']['max_attempts'])
        self.assertEqual(economy['limits']['max_concurrency'], 1)
        self.assertEqual(economy['roles']['reviewer']['reasoning_effort'], 'medium')
        self.assertEqual(quality['roles']['implementer']['reasoning_effort'], 'high')

    def test_actual_default_and_supported_efforts_control_selection(self):
        available = [model('cheap-sounding-model'), model('reported-default', ('minimal', 'medium'), default=True)]
        result = describe_routing('quality', available_models=available)
        self.assertTrue(all(role['model'] == 'reported-default' for role in result['roles'].values()))
        self.assertTrue(all(role['reasoning_effort'] in {'minimal', 'medium'} for role in result['roles'].values()))
        self.assertIn('adjusted', ' '.join(result['warnings']))

    def test_explicit_mapping_has_role_then_mode_then_default_precedence(self):
        available = [model('baseline', default=True), model('chosen-small'), model('chosen-review')]
        roles = route_roles('economy', available_models=available,
                            model_mapping={'default': 'baseline', 'economy': 'chosen-small', 'reviewer': 'chosen-review'})
        self.assertEqual(roles['implementer']['model'], 'chosen-small')
        self.assertEqual(roles['reviewer']['model'], 'chosen-review')
        self.assertEqual(roles['planner']['model'], 'chosen-small')

    def test_explicit_none_restores_reported_default(self):
        roles = route_roles(available_models=[model('baseline', default=True), model('custom')],
                            model_mapping={'default': 'custom', 'reviewer': None})
        self.assertEqual(roles['implementer']['model'], 'custom')
        self.assertEqual(roles['reviewer']['model'], 'baseline')

    def test_missing_default_does_not_guess_first_model(self):
        roles = route_roles(available_models=[model('not-known-to-be-default')])
        self.assertTrue(all(role['model'] is None for role in roles.values()))

    def test_explicit_models_require_known_account_availability(self):
        with self.assertRaisesRegex(ValueError, 'not reported'):
            route_roles(available_models=[model('actual', default=True)], model_mapping={'default': 'invented'})
        with self.assertRaisesRegex(ValueError, 'not reported'):
            route_roles(available_models=[], model_mapping={'default': 'explicit-but-unavailable'})
        result = describe_routing(model_mapping={'default': 'operator-supplied'})
        self.assertEqual(result['roles']['implementer']['model'], 'operator-supplied')
        self.assertFalse(result['capabilities_known'])

    def test_supported_effort_above_requested_is_reported_honestly(self):
        result = describe_routing('economy', available_models=[model('only-high', ('high',), default=True)])
        self.assertEqual(result['roles']['implementer']['reasoning_effort'], 'high')
        self.assertIn('low effort adjusted to supported high', ' '.join(result['warnings']))

    def test_snake_case_capabilities_and_none_effort(self):
        roles = route_roles(available_models=[{'id': 'actual-id', 'is_default': True,
                            'supported_reasoning_efforts': [{'reasoning_effort': 'none'}]}])
        self.assertEqual(roles['reviewer'], {'model': 'actual-id', 'reasoning_effort': 'none'})

    def test_malformed_capabilities_and_unknown_inputs_fail_closed(self):
        for kwargs in ({'mode': 'free'}, {'mode': {}}, {'model_mapping': {'account_quota': 'unlimited'}},
                       {'model_mapping': {'default': 'secret\x00name'}}, {'model_mapping': {'default': True}},
                       {'available_models': 'not a list'}, {'available_models': [{'model': 'x', 'isDefault': True,
                           'supportedReasoningEfforts': []}]},
                       {'available_models': [model('duplicate'), model('duplicate')]},
                       {'available_models': [model('one', default=True), model('two', default=True)]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                describe_routing(**kwargs)


if __name__ == '__main__':
    unittest.main()

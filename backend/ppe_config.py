"""Validated PPE policy, immutable snapshots and prompt construction."""
import json
from typing import Literal
from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

ITEMS = ('helmet', 'vest', 'boots')
PRESETS = {
    'construction': (True, True, True, 'safety'),
    'demo': (True, False, True, 'enclosed'),
    'laboratory': (False, False, True, 'enclosed'),
}
PROFILE_NAMES = {'construction': 'Construction Site', 'demo': 'School Demonstration',
                 'laboratory': 'Laboratory (example)', 'custom': 'Custom'}

class PPEConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    helmet: StrictBool
    vest: StrictBool
    boots: StrictBool
    footwear: Literal['safety', 'enclosed']

    @model_validator(mode='after')
    def at_least_one(self):
        if not any(getattr(self, item) for item in ITEMS):
            raise ValueError('Select at least one PPE requirement.')
        return self

    def snapshot(self):
        data = self.model_dump()
        values = (self.helmet, self.vest, self.boots, self.footwear)
        data['profile'] = next((key for key, preset in PRESETS.items() if preset == values), 'custom')
        data['version'] = 1
        return data

DEFAULT = PPEConfig(helmet=True, vest=False, boots=True, footwear='enclosed').snapshot()

def decode(raw):
    if raw is None:
        return None
    data = json.loads(raw) if isinstance(raw, str) else raw
    return data

def encode(config):
    return json.dumps(config, sort_keys=True) if config is not None else None

def summary(config):
    config = decode(config)
    if config is None:
        return 'Legacy - configuration not recorded'
    footwear = ('Enclosed shoes' if config['footwear'] == 'enclosed' else 'Apparent protective work boots')
    return (PROFILE_NAMES.get(config['profile'], 'Custom') + ' | Helmet: ' +
            ('Required' if config['helmet'] else 'Not assessed') + ' | Vest: ' +
            ('Required' if config['vest'] else 'Not assessed') + ' | Footwear: ' +
            (footwear if config['boots'] else 'Not assessed'))

def footwear_label(config):
    config = decode(config)
    return 'Enclosed footwear' if config and config['footwear'] == 'enclosed' else 'Boots (visual)'

def build_prompt(config):
    rules = {
        'helmet': 'Safety helmet: worn for a visible hard hat, missing for a clearly bare head or ordinary cap/hat, unclear if obstructed or outside the image.',
        'vest': 'High-visibility safety vest: worn for a visible high-visibility vest, missing if the visible torso clearly lacks one, unclear if obstructed or outside the image.',
        'boots': ('Enclosed footwear: worn for clearly enclosed shoes, sneakers or boots. Missing for slippers, flip-flops, sandals, open-toed shoes or bare feet. Unclear if not confidently visible.' if config['footwear'] == 'enclosed' else 'Protective work boots (visual only): worn for apparent sturdy enclosed work boots, missing for clearly absent boots such as bare feet, slippers, sandals or open-toed footwear. Ordinary closed shoes are ambiguous; use unclear. Appearance cannot prove safety certification.'),
    }
    lines = ['Assess this image for PPE compliance. Identify each visible person separately. Do not invent people. Never guess when obstructed.']
    if config['profile'] == 'construction':
        lines.append('Only count people appearing to work in a PPE-relevant setting.')
    for item in ITEMS:
        lines.append(rules[item] if config[item] else f'{item}: NOT ASSESSED. Return unclear in this field and its violation field; the backend will exclude it.')
    lines.append('For enabled items, image-level violation is yes if any person is clearly missing the item; no only if all are confirmed wearing it; otherwise unclear. If no people, worker_count=0, workers=[], all violation fields unclear. Match worker_count to workers length.')
    lines.append('Return ONLY valid JSON. Individual values: worn/missing/unclear. Violation values: yes/no/unclear. Example structure only, not a prediction:')
    lines.append(json.dumps({'worker_count': 1, 'workers': [{'position': 'center', 'helmet': 'unclear', 'vest': 'unclear', 'boots': 'unclear'}], **{f'{item}_violation': 'unclear' for item in ITEMS}}))
    return '\n'.join(lines)

def classify(parsed, config, validator, review_unclear_boots=False):
    """Ignore disabled items in classification, but NEVER persist them as worn/no."""
    masked = parsed.model_copy(deep=True)
    for item in ITEMS:
        if not config[item]:
            setattr(masked, f'{item}_violation', 'no' if masked.worker_count else 'unclear')
            for worker in masked.workers:
                setattr(worker, item, 'worn')
    status, warnings = validator(masked, review_unclear_boots=review_unclear_boots and config['boots'])
    fields = {f'{item}_violation': getattr(parsed, f'{item}_violation') if config[item] else 'not_assessed' for item in ITEMS}
    workers = [worker.model_dump() for worker in parsed.workers]
    for worker in workers:
        for item in ITEMS:
            if not config[item]:
                worker[item] = 'not_assessed'
    return status, warnings, fields, workers

"""Explicit synthetic PPE results. Never inspect pixels or fall back automatically."""
import json

PREFIX = 'SIMULATION:'
SCENARIOS = {
    'Compliant': ('worn', 'worn', 'worn'),
    'Missing helmet': ('missing', 'worn', 'worn'),
    'Missing vest': ('worn', 'missing', 'worn'),
    'Unsuitable footwear': ('worn', 'worn', 'missing'),
    'Multiple violations': ('missing', 'missing', 'missing'),
    'Obstructed footwear': ('worn', 'worn', 'unclear'),
    'No workers': None,
}
MODELS = [f'{PREFIX} {name}' for name in (*SCENARIOS, 'Cycle')]


def is_simulation(model):
    return isinstance(model, str) and model.startswith(PREFIX)


def sql_scope(source, column='model'):
    # Column names are internal constants, not user input. Both SQLite and PG
    # support substr. Avoid literal % in parameterised psycopg queries.
    if source not in ('real', 'simulation', 'all'):
        raise ValueError('Invalid data source.')
    if source == 'all':
        return '1=1'
    op = '=' if source == 'simulation' else '<>'
    return f"substr(COALESCE({column}, ''), 1, 11) {op} 'SIMULATION:'"


def response(model, frame_index=0):
    if model not in MODELS:
        raise ValueError('Unknown simulation scenario.')
    scenario = model[len(PREFIX)+1:]
    if scenario == 'Cycle':
        # Several consecutive compliant frames allow the normal episode logic
        # to close a simulated incident. Index is per saved video/live session.
        cycle = ('Compliant', 'Multiple violations', 'Multiple violations',
                 'Compliant', 'Compliant', 'Compliant', 'Obstructed footwear', 'No workers')
        scenario = cycle[frame_index % len(cycle)]
    values = SCENARIOS[scenario]
    items = ('helmet', 'vest', 'boots')
    workers = [] if values is None else [{'position': 'Simulated worker (not detected)', **dict(zip(items, values))}]
    flags = {'worn': 'no', 'missing': 'yes', 'unclear': 'unclear'}
    return json.dumps({'worker_count': len(workers), 'workers': workers,
                       **{f'{k}_violation': flags[v] for k, v in zip(items, values or ('unclear',)*3)}})

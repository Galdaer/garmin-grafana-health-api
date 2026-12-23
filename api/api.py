"""
Stat Check: typed, statistics-aware queries over the
database that garmin-grafana (garmin-fetch-data) writes: InfluxDB 1.x or
PostgreSQL. All database access goes through db.py.

Every analysis compares you with your own history (personal baselines,
Smallest Worthwhile Change, robust z-scores), not with population norms.
Read-only apart from the optional annotation and blood pressure endpoints,
which write to measurements of their own.

This is a general wellness tool. It is not a medical device and does not
diagnose, treat or predict any condition. See the README's disclaimer.

This file only puts the app together. The endpoints are in statcheck/, one
module per subject, and importing a module registers its endpoints. Its
public names are available here too, as api.<name>.
"""

import db  # noqa: F401 - api.db
import stats  # noqa: F401 - api.stats
from statcheck import (  # noqa: F401 - api.<module>, for settings and for replacing a function in tests
    beats,
    comparisons,
    data,
    energy,
    export,
    patterns,
    readiness,
    records,
    sleep,
    trends,
    vitals,
    web,
)
from statcheck.beats import *  # noqa: F401,F403
from statcheck.comparisons import *  # noqa: F401,F403
from statcheck.data import *  # noqa: F401,F403
from statcheck.energy import *  # noqa: F401,F403
from statcheck.export import *  # noqa: F401,F403
from statcheck.patterns import *  # noqa: F401,F403
from statcheck.readiness import *  # noqa: F401,F403
from statcheck.records import *  # noqa: F401,F403
from statcheck.sleep import *  # noqa: F401,F403
from statcheck.trends import *  # noqa: F401,F403
from statcheck.vitals import *  # noqa: F401,F403
from statcheck.web import app


@app.get("/health")
def health():
    return {"status": "ok"}

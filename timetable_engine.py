"""Timetable engine: CP-SAT (hard rules) + Simulated Annealing (soft rules).

The timetable is generated BEFORE students register, one year at a time:

    Year 1  ->  Year 2  ->  Year 3

Each year is solved with the earlier years already fixed, so:
  * rooms and professors used by an earlier year are not double-booked
  * RETAKE PROTECTION: if a Year 2 student must retake a Year 1 course,
    Year 2 classes avoid the times of that course's retake group
    (its last group). The same for Year 3 with Year 1 / Year 2 courses.
    So irregular students can take their retakes without a clash.

Groups
------
number of groups = course capacity / biggest suitable room (rounded up).
Every group gets lecture_sessions lectures (taught by the professor) and
tutorial_sessions tutorials (taught by a teaching assistant, unless the
course says the professor teaches tutorials too). 90 minutes each.

Year + major streams: stream k of Year 3 AI = Group k of every Year 3 AI
course and every common Year 3 course. Sessions of one stream never clash.

Stage 1 - CP-SAT finds a timetable that breaks NO hard rule:
  HC01 every session placed once      HC02 one session per room per period
  HC03 one session per professor      HC04 one session per stream per period
  HC05 room big enough / right type   HC06 only in the professor's available periods
  HC07 retake protection (see above)

Stage 2 - Simulated Annealing improves the soft rules:
  SC01 +5  session outside the professor's preferred periods
  SC02 +10 a stream has only one class on a day
  SC03 +20 a session that doesn't need a lab uses a lab (not in the score)

Quality score = max(0, 100 - 5 x SC01 - 10 x SC02)
"""
import math
import random
import time

from ortools.sat.python import cp_model

from db import execute, get_connection, get_setting, query

DAYS = ["Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]

SLOTS = [
    {"id": 1, "start": "09:00", "end": "10:30"},
    {"id": 2, "start": "10:30", "end": "12:00"},
    {"id": 3, "start": "12:00", "end": "13:30"},
    {"id": 4, "start": "13:30", "end": "15:00"},
    {"id": 5, "start": "15:00", "end": "16:30"},
    {"id": 6, "start": "16:30", "end": "18:00"},
]

MAJORS = {"ALL": "Common", "AI": "AI", "FIN": "FinTech", "MED": "Media"}

NOT_PREFERRED_PENALTY = 5
SINGLE_CLASS_DAY_PENALTY = 10
LAB_MISUSE_PENALTY = 20

PERIODS = len(DAYS) * len(SLOTS)


# =========================================================
# GROUPS (also used by registration)
# =========================================================

def group_plan(course, rooms):
    """(number of groups, seats per group) for a course."""
    fitting = [r["capacity"] for r in rooms if r["is_lab"] or not course["requires_lab"]]
    if not fitting:
        return 0, 0
    biggest = max(fitting)
    count = math.ceil(course["capacity"] / biggest)
    seats = math.ceil(course["capacity"] / count)
    return count, seats


# =========================================================
# STEP 1 - LOAD DATA
# =========================================================

def load_professors():
    """unavailable = periods the professor cannot teach (hard rule)
    preferred   = periods the professor likes (soft rule)
    A professor with nothing saved is available all week."""
    professors = {
        p["professor_id"]: {**p, "unavailable": set(), "preferred": set()}
        for p in query("SELECT professor_id, name FROM professors")
    }
    for row in query("SELECT * FROM professor_availability"):
        if row["professor_id"] in professors:
            professors[row["professor_id"]][row["status"]].add(
                (row["day"], row["slot_id"])
            )
    return professors


def build_sessions(courses, rooms):
    sessions = []
    for c in courses:
        count, seats = group_plan(c, rooms)
        c["groups"] = count
        tutor = c["professor_id"] if c["tutorials_by_professor"] else None
        for g in range(1, count + 1):
            for _ in range(c["lecture_sessions"]):
                sessions.append({**c, "group_no": g, "type": "lecture",
                                 "teacher": c["professor_id"],
                                 "needs_lab": False, "size": seats})
            for _ in range(c["tutorial_sessions"]):
                sessions.append({**c, "group_no": g, "type": "tutorial",
                                 "teacher": tutor,
                                 "needs_lab": c["requires_lab"], "size": seats})
    for i, s in enumerate(sessions):
        s["idx"] = i
        s["label"] = f"{s['course_code']} G{s['group_no']} {s['type']}"
    return sessions


def build_streams(courses):
    """Return {(year, major, k): set of (course_id, group_no)}."""
    cohorts = {(c["year"], c["major"]) for c in courses}
    years_with_tracks = {y for (y, m) in cohorts if m != "ALL"}
    cohorts = {
        (y, m) for (y, m) in cohorts
        if not (m == "ALL" and y in years_with_tracks)
    }

    streams = {}
    for (year, major) in sorted(cohorts):
        members = [
            c for c in courses
            if c["year"] == year and c["major"] in (major, "ALL") and c["groups"] > 0
        ]
        k_max = max((c["groups"] for c in members), default=0)
        for k in range(1, k_max + 1):
            streams[(year, major, k)] = {
                (c["course_id"], ((k - 1) % c["groups"]) + 1) for c in members
            }
    return streams


def retake_needs(year, courses, semester):
    """Earlier-year courses (offered this semester) that students of
    `year` still have to pass -> {course_id: number of students}."""
    offered = {c["course_id"]: c for c in courses if c["year"] < year}
    if not offered:
        return {}
    needs = {}
    for row in query(
        "SELECT s.student_id, s.major, c.course_id FROM students s "
        "JOIN courses c ON c.year < s.year AND c.semester = %s "
        "AND c.major IN ('ALL', s.major) "
        "WHERE s.year = %s AND NOT EXISTS ("
        "  SELECT 1 FROM results r WHERE r.student_id = s.student_id "
        "  AND r.course_id = c.course_id AND r.status = 'Passed')",
        (semester, year),
    ):
        if row["course_id"] in offered:
            needs[row["course_id"]] = needs.get(row["course_id"], 0) + 1
    return needs


# =========================================================
# STEP 2 - EXPLAIN PROBLEMS BEFORE SOLVING
# =========================================================

def validate(courses, sessions, rooms, professors, streams):
    errors = []

    for c in courses:
        if c["professor_id"] is None:
            errors.append(f"{c['course_code']} has no professor assigned.")
        if c["groups"] == 0:
            errors.append(f"{c['course_code']} needs a lab but there is no lab room.")
    if errors:
        return sorted(set(errors))

    for pid, prof in professors.items():
        lectures = sum(1 for s in sessions if s["teacher"] == pid)
        free = PERIODS - len(prof["unavailable"])
        if lectures > free:
            errors.append(
                f"{prof['name']} teaches {lectures} sessions per week but is "
                f"available in only {free} periods. Tick more available periods "
                "or let a teaching assistant give the tutorials."
            )

    labs = sum(1 for r in rooms if r["is_lab"])
    lab_sessions = sum(1 for s in sessions if s["needs_lab"])
    if lab_sessions > labs * PERIODS:
        errors.append(
            f"{lab_sessions} lab sessions but only {labs * PERIODS} lab periods. Add labs."
        )
    if len(sessions) > len(rooms) * PERIODS:
        errors.append(
            f"{len(sessions)} sessions but only {len(rooms) * PERIODS} room periods. "
            "Add rooms."
        )

    for (year, major, k), members in streams.items():
        needed = sum(1 for s in sessions if (s["course_id"], s["group_no"]) in members)
        if needed > PERIODS:
            errors.append(
                f"Year {year} {MAJORS.get(major, major)} group {k} has {needed} "
                f"sessions but the week has only {PERIODS} periods."
            )

    return sorted(set(errors))


# =========================================================
# STEP 3 - CP-SAT: A VALID TIMETABLE (HARD RULES ONLY)
# =========================================================

def valid_options(sessions, rooms, professors, busy_rooms, busy_teachers, blocked):
    """All (room, day, slot) each session may use.

    busy_rooms / busy_teachers: already used by an earlier year
    blocked: {session idx: set of (day, slot)} from retake protection
    """
    options = {}
    for s in sessions:
        prof = professors.get(s["teacher"])
        unavailable = prof["unavailable"] if prof else set()
        no_go = blocked.get(s["idx"], set())
        options[s["idx"]] = [
            (r["room_id"], day, slot["id"])
            for r in rooms
            if r["capacity"] >= s["size"] and (r["is_lab"] or not s["needs_lab"])
            for day in DAYS
            for slot in SLOTS
            if (day, slot["id"]) not in unavailable
            and (day, slot["id"]) not in no_go
            and (r["room_id"], day, slot["id"]) not in busy_rooms
            and (s["teacher"] is None
                 or (s["teacher"], day, slot["id"]) not in busy_teachers)
        ]
    return options


def solve_hard_rules(sessions, options, streams_of, time_limit):
    model = cp_model.CpModel()
    x = {}
    at_period = {}
    by_idx = {s["idx"]: s for s in sessions}

    for s in sessions:
        for (room, day, slot) in options[s["idx"]]:
            key = (s["idx"], room, day, slot)
            x[key] = model.new_bool_var(str(key))
            at_period.setdefault((day, slot), []).append(key)

    for s in sessions:                                                  # HC01
        model.add_exactly_one([x[(s["idx"], *o)] for o in options[s["idx"]]])

    for keys in at_period.values():
        by_room, by_teacher, by_stream = {}, {}, {}
        for k in keys:
            by_room.setdefault(k[1], []).append(x[k])                   # HC02
            teacher = by_idx[k[0]]["teacher"]
            if teacher is not None:                                     # HC03
                by_teacher.setdefault(teacher, []).append(x[k])
            for st in streams_of[k[0]]:                                 # HC04
                by_stream.setdefault(st, []).append(x[k])
        for group in (by_room, by_teacher, by_stream):
            for variables in group.values():
                if len(variables) > 1:
                    model.add_at_most_one(variables)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_search_workers = 8
    status = solver.solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, solver.status_name(status), solver.wall_time

    assignment = {
        k[0]: (k[1], k[2], k[3]) for k, v in x.items() if solver.value(v) == 1
    }
    return assignment, solver.status_name(status), solver.wall_time


# =========================================================
# STEP 4 - SIMULATED ANNEALING: IMPROVE SOFT RULES
# =========================================================

class Penalty:
    """Soft-rule penalty of a timetable, and of one session."""

    def __init__(self, sessions, professors, lab_rooms, streams_of):
        self.sessions = sessions
        self.professors = professors
        self.lab_rooms = lab_rooms
        self.streams_of = streams_of

    def not_preferred(self, i, day, slot):
        prof = self.professors.get(self.sessions[i]["teacher"])
        return bool(prof and prof["preferred"] and (day, slot) not in prof["preferred"])

    def session_cost(self, i, room, day, slot):
        cost = NOT_PREFERRED_PENALTY if self.not_preferred(i, day, slot) else 0
        if room in self.lab_rooms and not self.sessions[i]["needs_lab"]:
            cost += LAB_MISUSE_PENALTY
        return cost

    @staticmethod
    def day_cost(count):
        return SINGLE_CLASS_DAY_PENALTY if count == 1 else 0

    def total(self, assignment):
        day_count = {}
        cost = 0
        for i, (room, day, slot) in assignment.items():
            cost += self.session_cost(i, room, day, slot)
            for st in self.streams_of[i]:
                day_count[(st, day)] = day_count.get((st, day), 0) + 1
        cost += sum(self.day_cost(n) for n in day_count.values())
        return cost, day_count

    def counts(self, assignment):
        """(not-preferred sessions, single-class days)"""
        np_count = sum(
            1 for i, (room, day, slot) in assignment.items()
            if self.not_preferred(i, day, slot)
        )
        _, day_count = self.total(assignment)
        return np_count, sum(1 for n in day_count.values() if n == 1)


def simulated_annealing(sessions, options, assignment, penalty, streams_of,
                        iterations=60000, start_temp=30.0, cooling=0.9997, seed=7):
    """Move one session at a time to another valid (room, day, slot).

    - a move that breaks a hard rule is rejected
    - a better move is always accepted
    - a worse move is accepted with probability exp(-delta / temperature),
      so early on it can escape bad areas; as it cools it only improves
    """
    rng = random.Random(seed)
    current = dict(assignment)

    room_busy, teacher_busy, stream_busy = {}, {}, {}
    for i, (room, day, slot) in current.items():
        room_busy[(room, day, slot)] = i
        if sessions[i]["teacher"] is not None:
            teacher_busy[(sessions[i]["teacher"], day, slot)] = i
        for st in streams_of[i]:
            stream_busy[(st, day, slot)] = i

    cost, day_count = penalty.total(current)
    best, best_cost = dict(current), cost
    temp = start_temp
    movable = [i for i in current if len(options[i]) > 1]
    if not movable:
        return best, best_cost

    for _ in range(iterations):
        i = rng.choice(movable)
        new_room, new_day, new_slot = rng.choice(options[i])
        old_room, old_day, old_slot = current[i]
        temp *= cooling
        if (new_room, new_day, new_slot) == (old_room, old_day, old_slot):
            continue

        teacher = sessions[i]["teacher"]
        if room_busy.get((new_room, new_day, new_slot), i) != i:
            continue
        if teacher is not None and teacher_busy.get((teacher, new_day, new_slot), i) != i:
            continue
        if any(stream_busy.get((st, new_day, new_slot), i) != i for st in streams_of[i]):
            continue

        delta = (penalty.session_cost(i, new_room, new_day, new_slot)
                 - penalty.session_cost(i, old_room, old_day, old_slot))
        if new_day != old_day:
            for st in streams_of[i]:
                a = day_count.get((st, old_day), 0)
                b = day_count.get((st, new_day), 0)
                delta += (penalty.day_cost(a - 1) - penalty.day_cost(a)
                          + penalty.day_cost(b + 1) - penalty.day_cost(b))

        if delta <= 0 or rng.random() < math.exp(-delta / max(temp, 0.01)):
            del room_busy[(old_room, old_day, old_slot)]
            room_busy[(new_room, new_day, new_slot)] = i
            if teacher is not None:
                del teacher_busy[(teacher, old_day, old_slot)]
                teacher_busy[(teacher, new_day, new_slot)] = i
            for st in streams_of[i]:
                del stream_busy[(st, old_day, old_slot)]
                stream_busy[(st, new_day, new_slot)] = i
                if new_day != old_day:
                    day_count[(st, old_day)] -= 1
                    day_count[(st, new_day)] = day_count.get((st, new_day), 0) + 1
            current[i] = (new_room, new_day, new_slot)
            cost += delta
            if cost < best_cost:
                best, best_cost = dict(current), cost

    return best, best_cost


# =========================================================
# STEP 5 - GENERATE: YEAR 1 -> YEAR 2 -> YEAR 3
# =========================================================

def retake_blocks(year_sessions, needs, fixed_times, groups_of, streams, level):
    """Periods each session of this year must avoid (retake protection).

    level 2: every group of this year avoids the retake groups
    level 1: only the LAST group of each year/major avoids them
    level 0: no protection
    """
    if level == 0 or not needs:
        return {}
    protected = set()
    for c_id in needs:
        last = groups_of.get(c_id, 0)
        protected |= fixed_times.get((c_id, last), set())
    if not protected:
        return {}

    last_k = {}
    for (y, m, k) in streams:
        last_k[(y, m)] = max(last_k.get((y, m), 0), k)

    blocked = {}
    for s in year_sessions:
        member = (s["course_id"], s["group_no"])
        in_streams = [st for st, members in streams.items() if member in members]
        if level == 2 or any(st[2] == last_k[(st[0], st[1])] for st in in_streams):
            blocked[s["idx"]] = protected
    return blocked


def generate(years=None, base_run_id=None, time_limit=20, iterations=60000):
    """Generate the timetable for the chosen `years` (None = all years).

    Years that are NOT chosen are copied unchanged from `base_run_id`
    (e.g. the published run), and the chosen years are built around them:
    no room / professor double-booking and retake protection still apply.
    """
    semester = int(get_setting("current_semester", 1))
    rooms = query("SELECT * FROM rooms ORDER BY room_id")
    professors = load_professors()
    courses = query(
        "SELECT * FROM courses WHERE semester = %s ORDER BY year, major, course_code",
        (semester,),
    )

    if not courses:
        return {"status": "NO DATA", "errors": ["No courses in this semester."]}
    if not rooms:
        return {"status": "NO DATA", "errors": ["Add at least one room first."]}

    sessions = build_sessions(courses, rooms)
    streams = build_streams(courses)

    all_years = sorted({c["year"] for c in courses})
    years = sorted(set(years or all_years) & set(all_years))
    if not years:
        return {"status": "NO DATA", "errors": ["No courses for the chosen year(s)."]}

    chosen_courses = [c for c in courses if c["year"] in years]
    chosen_sessions = [s for s in sessions if s["year"] in years]
    errors = validate(chosen_courses, chosen_sessions, rooms, professors,
                      {k: v for k, v in streams.items() if k[0] in years})
    if errors:
        return {"status": "INVALID DATA", "errors": errors}

    streams_of = {
        s["idx"]: [st for st, members in streams.items()
                   if (s["course_id"], s["group_no"]) in members]
        for s in sessions
    }
    groups_of = {c["course_id"]: c["groups"] for c in courses}
    lab_rooms = {r["room_id"] for r in rooms if r["is_lab"]}
    penalty = Penalty(sessions, professors, lab_rooms, streams_of)

    final = {}                         # session idx -> (room, day, slot)
    cpsat_only = {}                    # same, before simulated annealing
    busy_rooms, busy_teachers = set(), set()
    fixed_times = {}                   # (course_id, group) -> {(day, slot)}
    years_report = []
    statuses = []
    cpsat_total, sa_total = 0.0, 0.0
    penalty_before_total = 0

    # ---------- copy the years that are kept from the base run ----------
    kept_years = []
    if base_run_id is not None:
        free_idx = {}
        for s in sessions:
            if s["year"] not in years:
                free_idx.setdefault(
                    (s["course_id"], s["group_no"], s["type"]), []
                ).append(s["idx"])
        rooms_now = {r["room_id"] for r in rooms}
        for e in query(
            "SELECT * FROM timetable_entries WHERE run_id = %s", (base_run_id,)
        ):
            ids = free_idx.get((e["course_id"], e["group_no"], e["session_type"]))
            if not ids or e["room_id"] not in rooms_now:
                continue
            i = ids.pop(0)
            final[i] = (e["room_id"], e["day"], e["slot_id"])
            cpsat_only[i] = final[i]
            busy_rooms.add(final[i])
            if sessions[i]["teacher"] is not None:
                busy_teachers.add((sessions[i]["teacher"], e["day"], e["slot_id"]))
            fixed_times.setdefault(
                (e["course_id"], e["group_no"]), set()
            ).add((e["day"], e["slot_id"]))
        kept_years = sorted({sessions[i]["year"] for i in final})

    for year in years:
        year_sessions = [s for s in sessions if s["year"] == year]
        needs = retake_needs(year, courses, semester)

        assignment = None
        for level in (2, 1, 0):
            blocked = retake_blocks(year_sessions, needs, fixed_times,
                                    groups_of, streams, level)
            options = valid_options(year_sessions, rooms, professors,
                                    busy_rooms, busy_teachers, blocked)
            if any(not options[s["idx"]] for s in year_sessions):
                continue
            assignment, status, seconds = solve_hard_rules(
                year_sessions, options, streams_of, time_limit
            )
            cpsat_total += seconds
            if assignment is not None:
                break

        if assignment is None:
            empty = [s["label"] for s in year_sessions if not options[s["idx"]]]
            return {"status": "INFEASIBLE", "errors": [
                f"Year {year} cannot be scheduled with the hard rules."
                + (f" No free room/period for: {', '.join(empty[:5])}." if empty else "")
                + " Check professor availability and rooms."
            ]}

        before, _ = penalty.total(assignment)
        cpsat_only.update(assignment)
        start = time.time()
        improved, after = simulated_annealing(
            sessions, options, assignment, penalty, streams_of, iterations
        )
        sa_total += time.time() - start
        penalty_before_total += before
        statuses.append(status)

        for i, (room, day, slot) in improved.items():
            final[i] = (room, day, slot)
            s = sessions[i]
            busy_rooms.add((room, day, slot))
            if s["teacher"] is not None:
                busy_teachers.add((s["teacher"], day, slot))
            fixed_times.setdefault((s["course_id"], s["group_no"]), set()).add((day, slot))

        years_report.append({
            "year": year,
            "sessions": len(year_sessions),
            "retakes": len(needs),
            "protection": {2: "all groups", 1: "last group", 0: "none"}[level]
            if needs else "not needed",
            "penalty_before": before,
            "penalty_after": after,
        })

    for year in kept_years:
        years_report.append({
            "year": year,
            "sessions": sum(1 for i in final if sessions[i]["year"] == year),
            "retakes": 0,
            "protection": f"kept from run #{base_run_id}",
            "penalty_before": "-",
            "penalty_after": "-",
        })
    years_report.sort(key=lambda y: y["year"])

    penalty_after_total, _ = penalty.total(final)
    np_count, single = penalty.counts(final)
    score = max(0, 100 - NOT_PREFERRED_PENALTY * np_count
                - SINGLE_CLASS_DAY_PENALTY * single)

    np_before, single_before = penalty.counts(cpsat_only)
    score_before = max(0, 100 - NOT_PREFERRED_PENALTY * np_before
                       - SINGLE_CLASS_DAY_PENALTY * single_before)

    entries = [
        {
            "course_id": sessions[i]["course_id"],
            "group_no": sessions[i]["group_no"],
            "session_type": sessions[i]["type"],
            "day": day, "slot_id": slot, "room_id": room,
            "professor_id": sessions[i]["teacher"],
        }
        for i, (room, day, slot) in final.items()
    ]

    status = "OPTIMAL" if all(s == "OPTIMAL" for s in statuses) else "FEASIBLE"
    run_id = save_run(semester, status, score, penalty_before_total,
                      penalty_after_total, np_count, single,
                      cpsat_total + sa_total, entries)

    return {
        "status": status,
        "run_id": run_id,
        "score_before": score_before,
        "score": score,
        "penalty_before": penalty_before_total,
        "penalty_after": penalty_after_total,
        "not_preferred": np_count,
        "single_class_days": single,
        "cpsat_time": cpsat_total,
        "sa_time": sa_total,
        "sessions": len(entries),
        "streams": len(streams),
        "years": years_report,
        "errors": [],
    }


# =========================================================
# STEP 6 - SAVE, PUBLISH, READ
# =========================================================

def save_run(semester, status, score, before, after, np_count, single, seconds, entries):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO timetable_runs (semester, status, score, penalty_cpsat, "
        "penalty_final, not_preferred, single_class_days, solve_seconds) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING run_id",
        (semester, status, score, before, after, np_count, single, round(seconds, 2)),
    )
    run_id = cur.fetchone()[0]
    for e in entries:
        cur.execute(
            "INSERT INTO timetable_entries (run_id, course_id, group_no, "
            "session_type, day, slot_id, room_id, professor_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (run_id, e["course_id"], e["group_no"], e["session_type"],
             e["day"], e["slot_id"], e["room_id"], e["professor_id"]),
        )
    conn.commit()
    cur.close()
    conn.close()
    return run_id


def publish(run_id):
    execute("UPDATE timetable_runs SET published = FALSE")
    execute("UPDATE timetable_runs SET published = TRUE WHERE run_id = %s", (run_id,))


def list_runs():
    return query("SELECT * FROM timetable_runs ORDER BY run_id DESC")


def published_run():
    rows = query("SELECT * FROM timetable_runs WHERE published = TRUE")
    return rows[0] if rows else None


ENTRY_SQL = """
    SELECT t.day, t.slot_id, t.course_id, c.course_code, c.course_name,
           c.year, c.major, t.group_no, t.session_type, r.room_name,
           COALESCE(p.name, 'Teaching Assistant') AS professor
    FROM timetable_entries t
    JOIN courses c ON c.course_id = t.course_id
    JOIN rooms r ON r.room_id = t.room_id
    LEFT JOIN professors p ON p.professor_id = t.professor_id
"""


def run_entries(run_id):
    return query(ENTRY_SQL + " WHERE t.run_id = %s", (run_id,))


def student_entries(student_id):
    """The published timetable, only the groups this student registered."""
    run = published_run()
    if run is None:
        return None
    return query(
        ENTRY_SQL + " JOIN enrollments e ON e.course_id = t.course_id "
        "AND e.group_no = t.group_no "
        "WHERE t.run_id = %s AND e.student_id = %s",
        (run["run_id"], student_id),
    )


def stream_entries(entries, year, major, k):
    """Group k of a year + major: the week a regular student would get."""
    groups = {}
    for e in entries:
        groups[e["course_id"]] = max(groups.get(e["course_id"], 0), e["group_no"])
    return [
        e for e in entries
        if e["year"] == year and e["major"] in (major, "ALL")
        and e["group_no"] == ((k - 1) % groups[e["course_id"]]) + 1
    ]


def week_grid(entries):
    """Rows = time slots, columns = days."""
    import pandas as pd

    grid = pd.DataFrame(
        "",
        index=[f"{s['start']}-{s['end']}" for s in SLOTS],
        columns=DAYS,
    )
    slot_names = {s["id"]: f"{s['start']}-{s['end']}" for s in SLOTS}
    for e in entries:
        text = (
            f"{e['course_code']} G{e['group_no']} {e['session_type']} "
            f"· {e['room_name']}"
        )
        cell = grid.loc[slot_names[e["slot_id"]], e["day"]]
        grid.loc[slot_names[e["slot_id"]], e["day"]] = (
            cell + " | " + text if cell else text
        )
    return grid
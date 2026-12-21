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
BIG_ROOM_PENALTY = 15     # keeps big rooms free for merged lectures (not in the score)

PERIODS = len(DAYS) * len(SLOTS)


# =========================================================
# GROUPS (also used by registration)
# =========================================================

_schema_ready = False


def ensure_schema():
    """New columns and settings, added safely to an existing database."""
    global _schema_ready
    if _schema_ready:
        return
    execute("""
        ALTER TABLE timetable_runs ADD COLUMN IF NOT EXISTS outcome VARCHAR(10) NOT NULL DEFAULT 'success';
        ALTER TABLE timetable_runs ADD COLUMN IF NOT EXISTS message TEXT;
        ALTER TABLE timetable_runs ADD COLUMN IF NOT EXISTS years VARCHAR(20);
        ALTER TABLE timetable_runs ADD COLUMN IF NOT EXISTS seed INT;
        ALTER TABLE timetable_entries ADD COLUMN IF NOT EXISTS merged BOOLEAN NOT NULL DEFAULT FALSE;
        INSERT INTO settings (key, value) VALUES
            ('students_y1', '90'), ('students_y2', '90'),
            ('students_y3_AI', '45'), ('students_y3_FIN', '45'), ('students_y3_MED', '45'),
            ('max_group_size', '45')
        ON CONFLICT (key) DO NOTHING;
    """)
    _schema_ready = True


def student_counts():
    """Students per year (Year 3 per major) and the max group size."""
    return {
        r["key"]: int(r["value"])
        for r in query(
            "SELECT key, value FROM settings "
            "WHERE key LIKE 'students_y%' OR key = 'max_group_size'"
        )
        if str(r["value"]).isdigit()
    }


def course_students(course, counts):
    """How many students take this course."""
    year, major = course["year"], course["major"]
    if year == 3 and major != "ALL":
        n = counts.get(f"students_y3_{major}")
    elif year == 3:
        parts = [v for k, v in counts.items() if k.startswith("students_y3_")]
        n = sum(parts) if parts else None
    else:
        n = counts.get(f"students_y{year}")
    return n if n else course["capacity"]


def group_plan(course, rooms, counts=None):
    """(number of groups, seats per group) for a course.

    students / max group size, rounded up. A group is never bigger than
    the biggest room it can use (a lab for lab courses).
    """
    if counts is None:
        counts = student_counts()
    fitting = [r["capacity"] for r in rooms if r["is_lab"] or not course["requires_lab"]]
    if not fitting:
        return 0, 0
    students = course_students(course, counts)
    limit = min(counts.get("max_group_size", max(fitting)), max(fitting))
    count = max(1, math.ceil(students / limit))
    seats = math.ceil(students / count)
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


def build_sessions(courses, rooms, professors, counts):
    """Sessions to place. Lectures are given by the professor, tutorials
    by a teaching assistant (unless the course says otherwise).

    A professor with LIMITED availability (free periods < 2 x sessions
    needed) gets MERGED lectures: several groups of the same course in one
    big hall at the same time, so they need fewer periods.
    """
    for c in courses:
        c["groups"], c["seats"] = group_plan(c, rooms, counts)

    needed = {}
    for c in courses:
        per_group = c["lecture_sessions"] + (
            c["tutorial_sessions"] if c["tutorials_by_professor"] else 0)
        needed[c["professor_id"]] = needed.get(c["professor_id"], 0) + per_group * c["groups"]
    limited = {
        pid for pid, n in needed.items()
        if pid in professors and n > 0
        and PERIODS - len(professors[pid]["unavailable"]) < 2 * n
    }

    halls = [r["capacity"] for r in rooms if not r["is_lab"]] or [r["capacity"] for r in rooms]
    biggest_hall = max(halls) if halls else 0

    sessions = []
    for c in courses:
        count, seats = c["groups"], c["seats"]
        tutor = c["professor_id"] if c["tutorials_by_professor"] else None
        groups = list(range(1, count + 1))

        per_lecture = 1
        if c["professor_id"] in limited and count > 1 and seats:
            per_lecture = max(1, biggest_hall // seats)
        chunks = [groups[i:i + per_lecture] for i in range(0, count, per_lecture)]

        for chunk in chunks:
            for _ in range(c["lecture_sessions"]):
                sessions.append({**c, "group_no": chunk[0], "groups": chunk,
                                 "type": "lecture", "teacher": c["professor_id"],
                                 "needs_lab": False, "size": seats * len(chunk),
                                 "merged": len(chunk) > 1})
        for g in groups:
            for _ in range(c["tutorial_sessions"]):
                sessions.append({**c, "group_no": g, "groups": [g],
                                 "type": "tutorial", "teacher": tutor,
                                 "needs_lab": c["requires_lab"], "size": seats,
                                 "merged": False})
    for i, s in enumerate(sessions):
        s["idx"] = i
        s["label"] = (f"{s['course_code']} G{'+'.join(map(str, s['groups']))} "
                      f"{s['type']}")
    return sessions, limited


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

    for s in sessions:
        fitting = [r["capacity"] for r in rooms if r["is_lab"] or not s["needs_lab"]]
        if fitting and max(fitting) < s["size"]:
            errors.append(
                f"No {'lab' if s['needs_lab'] else 'room'} holds {s['size']} students "
                f"for {s['label']} (biggest = {max(fitting)}). Lower the max group size "
                "or add a bigger room."
            )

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


def solve_hard_rules(sessions, options, streams_of, time_limit, seed=0):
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
    solver.parameters.random_seed = seed % 2_000_000_000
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

    def __init__(self, sessions, professors, lab_rooms, streams_of,
                 big_rooms=frozenset()):
        self.sessions = sessions
        self.professors = professors
        self.lab_rooms = lab_rooms
        self.streams_of = streams_of
        self.big_rooms = big_rooms          # kept for merged lectures

    def not_preferred(self, i, day, slot):
        prof = self.professors.get(self.sessions[i]["teacher"])
        return bool(prof and prof["preferred"] and (day, slot) not in prof["preferred"])

    def session_cost(self, i, room, day, slot):
        cost = NOT_PREFERRED_PENALTY if self.not_preferred(i, day, slot) else 0
        if room in self.lab_rooms and not self.sessions[i]["needs_lab"]:
            cost += LAB_MISUSE_PENALTY
        if room in self.big_rooms and not self.sessions[i]["merged"]:
            cost += BIG_ROOM_PENALTY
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
        in_streams = [st for st, members in streams.items()
                      if any((s["course_id"], g) in members for g in s["groups"])]
        if level == 2 or any(st[2] == last_k[(st[0], st[1])] for st in in_streams):
            blocked[s["idx"]] = protected
    return blocked


def generate(years=None, base_run_id=None, time_limit=20, iterations=60000, seed=None):
    """Generate the timetable for the chosen `years` (None = all years).

    Years that are NOT chosen are copied unchanged from `base_run_id`
    (e.g. the published run), and the chosen years are built around them:
    no room / professor double-booking and retake protection still apply.
    """
    ensure_schema()
    semester = int(get_setting("current_semester", 1))
    # a new random seed for every attempt, so each regeneration is different
    seed = seed if seed is not None else random.randrange(1, 1_000_000)
    rng = random.Random(seed)
    years_text = ",".join(str(y) for y in sorted(years)) if years else "all"
    started = time.time()

    def fail(status, errors):
        """Every unsuccessful attempt is saved too, with its reason."""
        run_id = save_failed_run(semester, status, errors, years_text, seed,
                                 time.time() - started)
        return {"status": status, "errors": errors, "run_id": run_id, "seed": seed}

    rooms = query("SELECT * FROM rooms ORDER BY room_id")
    professors = load_professors()
    counts = student_counts()
    courses = query(
        "SELECT * FROM courses WHERE semester = %s ORDER BY year, major, course_code",
        (semester,),
    )

    if not courses:
        return fail("NO DATA", ["No courses in this semester."])
    if not rooms:
        return fail("NO DATA", ["Add at least one room first."])

    sessions, limited = build_sessions(courses, rooms, professors, counts)
    streams = build_streams(courses)

    all_years = sorted({c["year"] for c in courses})
    years = sorted(set(years or all_years) & set(all_years))
    if not years:
        return fail("NO DATA", ["No courses for the chosen year(s)."])

    chosen_courses = [c for c in courses if c["year"] in years]
    chosen_sessions = [s for s in sessions if s["year"] in years]
    errors = validate(chosen_courses, chosen_sessions, rooms, professors,
                      {k: v for k, v in streams.items() if k[0] in years})
    if errors:
        return fail("INVALID DATA", errors)

    streams_of = {
        s["idx"]: [st for st, members in streams.items()
                   if any((s["course_id"], g) in members for g in s["groups"])]
        for s in sessions
    }
    groups_of = {c["course_id"]: c["groups"] for c in courses}
    lab_rooms = {r["room_id"] for r in rooms if r["is_lab"]}
    max_group = counts.get("max_group_size", 45)
    # big halls (room for 2+ groups) are kept free for merged lectures of
    # doctors with limited availability; only needed when there are any
    any_merged = any(s["merged"] for s in sessions)
    big_rooms = frozenset(
        r["room_id"] for r in rooms
        if any_merged and not r["is_lab"] and r["capacity"] >= 2 * max_group
    )
    penalty = Penalty(sessions, professors, lab_rooms, streams_of, big_rooms)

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
                    (s["course_id"], s["groups"][0], s["type"]), []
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
            for g in sessions[i]["groups"]:
                fixed_times.setdefault(
                    (e["course_id"], g), set()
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
            for opts in options.values():
                rng.shuffle(opts)       # a different search order each attempt
            assignment, status, seconds = solve_hard_rules(
                year_sessions, options, streams_of, time_limit,
                seed=rng.randrange(1, 1_000_000)
            )
            cpsat_total += seconds
            if assignment is not None:
                break

        if assignment is None:
            empty = [s["label"] for s in year_sessions if not options[s["idx"]]]
            return fail("INFEASIBLE", [
                f"Year {year} cannot be scheduled with the hard rules."
                + (f" No free room/period for: {', '.join(empty[:5])}." if empty else "")
                + " Check professor availability and rooms."
            ])

        before, _ = penalty.total(assignment)
        cpsat_only.update(assignment)
        start = time.time()
        improved, after = simulated_annealing(
            sessions, options, assignment, penalty, streams_of, iterations,
            seed=rng.randrange(1, 1_000_000)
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
            for g in s["groups"]:
                fixed_times.setdefault((s["course_id"], g), set()).add((day, slot))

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
            "group_no": g,
            "session_type": sessions[i]["type"],
            "day": day, "slot_id": slot, "room_id": room,
            "professor_id": sessions[i]["teacher"],
            "merged": sessions[i]["merged"],
        }
        for i, (room, day, slot) in final.items()
        for g in sessions[i]["groups"]
    ]

    status = "OPTIMAL" if all(s == "OPTIMAL" for s in statuses) else "FEASIBLE"
    run_id = save_run(semester, status, score, penalty_before_total,
                      penalty_after_total, np_count, single,
                      cpsat_total + sa_total, entries, years_text, seed)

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
        "sessions": len(final),
        "merged": sum(1 for i in final if sessions[i]["merged"]),
        "limited": sorted(professors[p]["name"] for p in limited),
        "seed": seed,
        "streams": len(streams),
        "years": years_report,
        "errors": [],
    }


# =========================================================
# STEP 6 - SAVE, PUBLISH, READ
# =========================================================

def save_failed_run(semester, status, errors, years_text, seed, seconds):
    """An unsuccessful attempt: no timetable, but its reason is kept."""
    ensure_schema()
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO timetable_runs (semester, status, score, penalty_cpsat, "
        "penalty_final, not_preferred, single_class_days, solve_seconds, "
        "outcome, message, years, seed) "
        "VALUES (%s, %s, 0, 0, 0, 0, 0, %s, 'failed', %s, %s, %s) RETURNING run_id",
        (semester, status, round(seconds, 2), " | ".join(errors)[:2000], years_text, seed),
    )
    run_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    return run_id


def save_run(semester, status, score, before, after, np_count, single, seconds,
             entries, years_text="all", seed=None):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO timetable_runs (semester, status, score, penalty_cpsat, "
        "penalty_final, not_preferred, single_class_days, solve_seconds, "
        "outcome, years, seed) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'success', %s, %s) RETURNING run_id",
        (semester, status, score, before, after, np_count, single, round(seconds, 2),
         years_text, seed),
    )
    run_id = cur.fetchone()[0]
    for e in entries:
        cur.execute(
            "INSERT INTO timetable_entries (run_id, course_id, group_no, "
            "session_type, day, slot_id, room_id, professor_id, merged) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (run_id, e["course_id"], e["group_no"], e["session_type"],
             e["day"], e["slot_id"], e["room_id"], e["professor_id"], e["merged"]),
        )
    conn.commit()
    cur.close()
    conn.close()
    return run_id


def publish(run_id):
    """Only a successful attempt can be published."""
    execute("UPDATE timetable_runs SET published = FALSE")
    execute("UPDATE timetable_runs SET published = TRUE "
            "WHERE run_id = %s AND outcome = 'success'", (run_id,))


def list_runs(include_failed=False):
    """Successful attempts (newest first); with include_failed, every attempt."""
    ensure_schema()
    if include_failed:
        return query("SELECT * FROM timetable_runs ORDER BY run_id DESC")
    return query("SELECT * FROM timetable_runs WHERE outcome = 'success' "
                 "ORDER BY run_id DESC")


def published_run():
    rows = query("SELECT * FROM timetable_runs WHERE published = TRUE")
    return rows[0] if rows else None


ENTRY_SQL = """
    SELECT t.day, t.slot_id, t.course_id, c.course_code, c.course_name,
           c.year, c.major, t.group_no, t.session_type, r.room_name, t.merged,
           COALESCE(p.name, 'Teaching Assistant') AS professor
    FROM timetable_entries t
    JOIN courses c ON c.course_id = t.course_id
    JOIN rooms r ON r.room_id = t.room_id
    LEFT JOIN professors p ON p.professor_id = t.professor_id
"""


def run_entries(run_id):
    ensure_schema()
    return query(ENTRY_SQL + " WHERE t.run_id = %s", (run_id,))


def student_entries(student_id):
    """The published timetable, only the groups this student registered."""
    ensure_schema()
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


# =========================================================
# aSc-STYLE TIMETABLE (coloured grid: days down, periods across)
# =========================================================

PALETTE = [
    "#FFD6A5", "#CAFFBF", "#9BF6FF", "#BDB2FF", "#FFC6FF", "#FDFFB6",
    "#A0C4FF", "#FFADAD", "#B9FBC0", "#F1C0E8", "#CFBAF0", "#98F5E1",
    "#FBF8CC", "#E2ECE9", "#FDE4CF", "#D0F4DE",
]


def course_color(code):
    """Same course = same colour everywhere."""
    return PALETTE[sum(ord(ch) for ch in code) % len(PALETTE)]


def week_html(entries, title="", subtitle=""):
    """Timetable like aSc Timetables: rows = days, columns = periods,
    one coloured block per session (course, group, type, teacher, room)."""
    from html import escape

    # a merged lecture is stored once per group: show it once, as G1+G2
    joined = {}
    for e in entries:
        key = (e["day"], e["slot_id"], e["course_code"], e["session_type"],
               e["room_name"], e["professor"])
        if key in joined:
            joined[key]["groups"].append(e["group_no"])
        else:
            joined[key] = {**e, "groups": [e["group_no"]]}

    cells = {}
    for e in joined.values():
        cells.setdefault((e["day"], e["slot_id"]), []).append(e)

    # every course in this timetable gets its own colour
    codes = sorted({e["course_code"] for e in entries})
    colors = {c: PALETTE[i % len(PALETTE)] for i, c in enumerate(codes)}

    head = "".join(
        f'<th><div class="pn">{s["id"]}</div><div class="pt">{s["start"]}–{s["end"]}</div></th>'
        for s in SLOTS
    )
    rows = []
    for day in DAYS:
        tds = []
        for s in SLOTS:
            blocks = []
            for e in sorted(cells.get((day, s["id"]), []), key=lambda x: x["course_code"]):
                kind = "Lec" if e["session_type"] == "lecture" else "Tut"
                blocks.append(
                    f'<div class="blk" style="background:{colors[e["course_code"]]}">'
                    f'<div class="code">{escape(e["course_code"])}</div>'
                    f'<div class="sub">G{"+".join(str(g) for g in sorted(e["groups"]))} · {kind}'
                    + (' · merged hall' if len(e["groups"]) > 1 or e.get("merged") else '') + '</div>'
                    f'<div class="sub">{escape(e["professor"])}</div>'
                    f'<div class="room">{escape(e["room_name"])}</div></div>'
                )
            tds.append(f'<td>{"".join(blocks)}</td>')
        rows.append(f'<tr><th class="day">{day}</th>{"".join(tds)}</tr>')

    return f"""
<style>
.asc {{ font-family: Arial, Helvetica, sans-serif; color:#14213D; }}
.asc h3 {{ margin:0 0 2px 0; font-size:22px; }}
.asc .st {{ margin:0 0 10px 0; color:#4A5670; font-size:13px; }}
.asc table {{ border-collapse:collapse; width:100%; table-layout:fixed; }}
.asc th, .asc td {{ border:1px solid #8A93A6; padding:3px; vertical-align:top; }}
.asc thead th {{ background:#14213D; color:#fff; text-align:center; }}
.asc .pn {{ font-size:18px; font-weight:bold; }}
.asc .pt {{ font-size:11px; opacity:.85; }}
.asc th.day {{ background:#E8ECF3; width:95px; text-align:left; font-size:14px; padding:6px; }}
.asc td {{ height:78px; background:#FFFFFF; }}
.asc .blk {{ border:1px solid rgba(0,0,0,.25); border-radius:4px; padding:3px 5px; margin-bottom:3px;
            line-height:1.2; }}
.asc .code {{ font-weight:bold; font-size:14px; }}
.asc .sub {{ font-size:11px; }}
.asc .room {{ font-size:11px; font-weight:bold; text-align:right; }}
@media print {{ .asc td {{ height:auto; }} }}
</style>
<div class="asc">
<h3>{escape(title)}</h3><p class="st">{escape(subtitle)}</p>
<table><thead><tr><th style="width:95px"></th>{head}</tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
"""


def week_html_page(entries, title="", subtitle=""):
    """A full page to download and print."""
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title></head><body style='margin:24px'>"
        + week_html(entries, title, subtitle)
        + "</body></html>"
    )

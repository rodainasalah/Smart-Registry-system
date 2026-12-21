"""Registration rules: runs AFTER the admin publishes the timetable.

Rules
-----
1. Registration opens only when a timetable is published.
2. A course can be taken only if ALL its prerequisites are Passed.
   Example: MTH205 (Mathematics for ML) failed -> AML206 (Applied ML) locked.
3. Only courses of the current semester, of the student's major
   (or common courses), and not above the student's year.
4. Each course has groups; the student picks a group and sees its times.
   Number of groups = capacity / biggest suitable room (rounded up).
5. A group is refused if it is full or its times clash with another
   course the student already registered.
6. Total credit hours cannot go above the max_credits setting.
"""
from db import execute, get_setting, query
from timetable_engine import DAYS, MAJORS, SLOTS, group_plan, published_run

PRIORITY = {"retake": 1, "missing": 2, "current": 3}
SHORT_DAY = {d: d[:3] for d in DAYS}
SLOT_START = {s["id"]: s["start"] for s in SLOTS}


# =========================================================
# PUBLISHED TIMETABLE
# =========================================================

def registration_open():
    return published_run() is not None


def group_times(course_id, group_no):
    """[(day, slot_id, type), ...] of a group in the published timetable."""
    run = published_run()
    if run is None:
        return []
    return [
        (r["day"], r["slot_id"], r["session_type"])
        for r in query(
            "SELECT day, slot_id, session_type FROM timetable_entries "
            "WHERE run_id = %s AND course_id = %s AND group_no = %s "
            "ORDER BY session_type",
            (run["run_id"], course_id, group_no),
        )
    ]


def times_text(times):
    return ", ".join(f"{SHORT_DAY[d]} {SLOT_START[s]}" for d, s, _ in times)


def student_busy(student_id, ignore_course=None):
    """{(day, slot): course_code} for the student's registered groups."""
    run = published_run()
    if run is None:
        return {}
    busy = {}
    for r in query(
        "SELECT t.day, t.slot_id, c.course_code FROM enrollments e "
        "JOIN timetable_entries t ON t.course_id = e.course_id "
        "AND t.group_no = e.group_no AND t.run_id = %s "
        "JOIN courses c ON c.course_id = e.course_id "
        "WHERE e.student_id = %s AND e.course_id <> COALESCE(%s, -1)",
        (run["run_id"], student_id, ignore_course),
    ):
        busy[(r["day"], r["slot_id"])] = r["course_code"]
    return busy


def clash_with(times, busy):
    """Return a message if any of these times is already taken."""
    for d, s, _ in times:
        if (d, s) in busy:
            return f"clashes with {busy[(d, s)]} ({SHORT_DAY[d]} {SLOT_START[s]})"
    return None


# =========================================================
# GROUPS
# =========================================================

def groups_for_course(course, busy=None):
    """Groups of a course with seats left, times and clash info."""
    rooms = query("SELECT capacity, is_lab FROM rooms")
    count, seats = group_plan(course, rooms)

    # after publishing, the groups and their rooms come from the timetable:
    # seats = the smallest room the group uses, never above the max group size
    room_seats = {}
    run = published_run()
    if run is not None:
        for row in query(
            "SELECT t.group_no, MIN(r.capacity) AS seats FROM timetable_entries t "
            "JOIN rooms r ON r.room_id = t.room_id "
            "WHERE t.run_id = %s AND t.course_id = %s GROUP BY t.group_no",
            (run["run_id"], course["course_id"]),
        ):
            room_seats[row["group_no"]] = row["seats"]
    if room_seats:
        count = max(room_seats)
    if count == 0:
        return []
    max_group = int(get_setting("max_group_size", seats) or seats)

    taken = {
        row["group_no"]: row["n"]
        for row in query(
            "SELECT group_no, COUNT(*) AS n FROM enrollments "
            "WHERE course_id = %s GROUP BY group_no",
            (course["course_id"],),
        )
    }

    groups = []
    for g in range(1, count + 1):
        times = group_times(course["course_id"], g)
        size = min(room_seats.get(g, seats), max(max_group, seats))
        groups.append({
            "group_no": g,
            "size": size,
            "taken": taken.get(g, 0),
            "free": size - taken.get(g, 0),
            "times": times,
            "times_text": times_text(times),
            "clash": clash_with(times, busy) if busy is not None else None,
        })
    return groups


# =========================================================
# COURSE STATUS FOR ONE STUDENT
# =========================================================

def load_student(student_id):
    rows = query("SELECT * FROM students WHERE student_id = %s", (student_id,))
    return rows[0] if rows else None


def course_options(student_id):
    """Every course of the current semester with its status for this student.

    status: retake | missing | current          -> can register
            passed | locked | future | other    -> cannot register
    """
    student = load_student(student_id)
    semester = int(get_setting("current_semester", 1))

    results = {
        r["course_id"]: r["status"]
        for r in query(
            "SELECT course_id, status FROM results WHERE student_id = %s",
            (student_id,),
        )
    }

    prereqs = {}
    for row in query(
        "SELECT p.course_id, c.course_id AS pre_id, c.course_code "
        "FROM prerequisites p JOIN courses c ON c.course_id = p.prerequisite_id"
    ):
        prereqs.setdefault(row["course_id"], []).append(row)

    registered = {
        r["course_id"]: r["group_no"]
        for r in query(
            "SELECT course_id, group_no FROM enrollments WHERE student_id = %s",
            (student_id,),
        )
    }

    options = []
    courses = query(
        "SELECT * FROM courses WHERE semester = %s ORDER BY year, major, course_code",
        (semester,),
    )

    for course in courses:
        cid = course["course_id"]
        not_passed = [
            p["course_code"]
            for p in prereqs.get(cid, [])
            if results.get(p["pre_id"]) != "Passed"
        ]

        if results.get(cid) == "Passed":
            status, reason = "passed", "Already passed"
        elif course["year"] > student["year"]:
            status, reason = "future", f"Year {course['year']} course"
        elif course["major"] not in ("ALL", student["major"]):
            status = "other"
            reason = f"{MAJORS.get(course['major'], course['major'])} major course"
        elif not_passed:
            status = "locked"
            reason = "Must pass " + ", ".join(not_passed) + " first"
        elif results.get(cid) == "Failed":
            status, reason = "retake", "Failed before - retake"
        elif course["year"] < student["year"]:
            status, reason = "missing", f"Not taken from Year {course['year']}"
        else:
            status, reason = "current", f"Year {course['year']} course"

        options.append({
            **course,
            "status": status,
            "reason": reason,
            "can_register": status in PRIORITY,
            "registered_group": registered.get(cid),
        })

    return options


def is_irregular(student_id):
    """Irregular = has a failed course or a missing course from an earlier year."""
    student = load_student(student_id)
    failed = query(
        "SELECT 1 FROM results WHERE student_id = %s AND status = 'Failed'",
        (student_id,),
    )
    missing = query(
        "SELECT 1 FROM courses c WHERE c.year < %s AND NOT EXISTS ("
        "SELECT 1 FROM results r WHERE r.student_id = %s "
        "AND r.course_id = c.course_id AND r.status = 'Passed')",
        (student["year"], student_id),
    )
    return bool(failed or missing)


# =========================================================
# AI RECOMMENDATION + STUDY PLAN
# =========================================================

def unlock_counts():
    """How many courses each course opens (directly or later in the chain)."""
    direct = {}
    for r in query("SELECT course_id, prerequisite_id FROM prerequisites"):
        direct.setdefault(r["prerequisite_id"], set()).add(r["course_id"])

    def opened(course_id, seen):
        for nxt in direct.get(course_id, ()):
            if nxt not in seen:
                seen.add(nxt)
                opened(nxt, seen)
        return seen

    codes = {c["course_id"]: c["course_code"] for c in query(
        "SELECT course_id, course_code FROM courses")}
    return {cid: sorted(codes[n] for n in opened(cid, set())) for cid in codes}


def generate_plan(student_id, max_credits=None):
    """🤖 AI recommendation (constraint optimisation with OR-Tools CP-SAT).

    Picks the BEST set of courses + groups for an irregular student:
      - no two chosen groups at the same time      (hard)
      - group must have free seats                 (hard)
      - total credit hours <= max_credits           (hard)
      - maximise the value of the plan:
            retake            100 points
            missing course     60 points (+10 per year it is overdue)
            this year's course 40 points
            +15 for every course it unlocks (prerequisite chains)
    Courses that cannot fit get a reason: the clash or the credit limit.
    """
    from ortools.sat.python import cp_model

    if max_credits is None:
        max_credits = int(get_setting("max_credits", 21))

    student = load_student(student_id)
    eligible = [c for c in course_options(student_id) if c["can_register"]]
    unlocks = unlock_counts()

    model = cp_model.CpModel()
    choose = {}        # (course_id, group_no) -> bool var
    groups_of = {}
    value = {}

    for course in eligible:
        cid = course["course_id"]
        groups = [
            g for g in groups_for_course(course)
            if g["free"] > 0 or g["group_no"] == course["registered_group"]
        ]
        groups_of[cid] = groups
        points = {"retake": 100, "missing": 60, "current": 40}[course["status"]]
        if course["status"] == "missing":
            points += 10 * (student["year"] - course["year"])
        points += 15 * len(unlocks.get(cid, []))
        value[cid] = points
        for g in groups:
            choose[(cid, g["group_no"])] = model.new_bool_var(f"c{cid}_g{g['group_no']}")
        if groups:
            model.add_at_most_one(choose[(cid, g["group_no"])] for g in groups)

    # no clashes
    at_time = {}
    for course in eligible:
        for g in groups_of[course["course_id"]]:
            for d, s, _ in g["times"]:
                at_time.setdefault((d, s), []).append(
                    choose[(course["course_id"], g["group_no"])]
                )
    for variables in at_time.values():
        if len(variables) > 1:
            model.add_at_most_one(variables)

    # credit limit
    credits = {c["course_id"]: c["credit_hours"] for c in eligible}
    model.add(
        sum(credits[cid] * v for (cid, _), v in choose.items()) <= max_credits
    )

    model.maximize(sum(value[cid] * v for (cid, _), v in choose.items()))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 10
    solver.solve(model)

    chosen = {
        cid: g for (cid, g), v in choose.items() if solver.value(v) == 1
    }
    busy = {}
    for course in eligible:
        g = chosen.get(course["course_id"])
        if g:
            for d, s, _ in next(x for x in groups_of[course["course_id"]]
                                if x["group_no"] == g)["times"]:
                busy[(d, s)] = course["course_code"]

    total = sum(credits[cid] for cid in chosen)
    plan = []
    for course in eligible:
        cid = course["course_id"]
        why = {"retake": "retake (failed before)",
               "missing": f"missing from Year {course['year']}",
               "current": "this year's course"}[course["status"]]
        if unlocks.get(cid):
            why += " · unlocks " + ", ".join(unlocks[cid][:3])

        note = ""
        if cid not in chosen:
            if not groups_of[cid]:
                note = "not recommended: all groups are full"
            else:
                clashes = [
                    clash_with(g["times"], busy) for g in groups_of[cid]
                ]
                if all(clashes):
                    note = "not recommended: every group " + clashes[0]
                else:
                    note = "not recommended: credit limit (lower priority)"

        plan.append({
            **course,
            "suggested": cid in chosen,
            "suggested_group": chosen.get(cid),
            "value": value[cid],
            "why": why,
            "note": note,
        })

    plan.sort(key=lambda c: (not c["suggested"], -c["value"]))
    return plan, total


def study_plan(student_id):
    """Every course the student needs for Years 1-3 with its status."""
    student = load_student(student_id)
    results = {
        r["course_id"]: r["status"]
        for r in query(
            "SELECT course_id, status FROM results WHERE student_id = %s",
            (student_id,),
        )
    }
    registered = {
        r["course_id"]: r["group_no"]
        for r in query(
            "SELECT course_id, group_no FROM enrollments WHERE student_id = %s",
            (student_id,),
        )
    }
    majors = ("ALL", student["major"]) if student["major"] != "ALL" else ("ALL",)
    rows = []
    for c in query(
        "SELECT * FROM courses WHERE major IN %s ORDER BY year, semester, course_code",
        (majors,),
    ):
        if c["course_id"] in registered:
            status = f"📝 Registered (G{registered[c['course_id']]})"
        elif results.get(c["course_id"]) == "Passed":
            status = "✅ Passed"
        elif results.get(c["course_id"]) == "Failed":
            status = "❌ Failed - must retake"
        elif c["year"] < student["year"]:
            status = "⚠️ Missing"
        else:
            status = "⏳ Remaining"
        rows.append({
            "Year": c["year"],
            "Semester": c["semester"],
            "Code": c["course_code"],
            "Course": c["course_name"],
            "Credits": c["credit_hours"],
            "Status": status,
        })
    return rows


# =========================================================
# REGISTER
# =========================================================

def registered_credits(student_id, ignore_course=None):
    rows = query(
        "SELECT COALESCE(SUM(c.credit_hours), 0) AS total "
        "FROM enrollments e JOIN courses c USING (course_id) "
        "WHERE e.student_id = %s AND e.course_id <> COALESCE(%s, -1)",
        (student_id, ignore_course),
    )
    return int(rows[0]["total"])


def register(student_id, course_id, group_no, registered_by="student",
             max_credits=None):
    """Register one course. Returns (True, message) or (False, reason)."""
    if not registration_open():
        return False, "Registration opens after the timetable is published."

    option = next(
        (c for c in course_options(student_id) if c["course_id"] == course_id),
        None,
    )
    if option is None:
        return False, "This course is not offered this semester."
    if not option["can_register"]:
        return False, f"{option['course_code']}: {option['reason']}."

    if max_credits is None:
        max_credits = int(get_setting("max_credits", 21))
    if registered_credits(student_id, course_id) + option["credit_hours"] > max_credits:
        return False, f"Credit limit reached ({max_credits} credit hours)."

    busy = student_busy(student_id, ignore_course=course_id)
    group = next(
        (g for g in groups_for_course(option, busy) if g["group_no"] == group_no),
        None,
    )
    if group is None:
        return False, "This group does not exist."
    if group["free"] <= 0 and option["registered_group"] != group_no:
        return False, f"Group {group_no} of {option['course_code']} is full."
    if group["clash"]:
        return False, f"{option['course_code']} G{group_no} {group['clash']}."

    execute(
        "INSERT INTO enrollments (student_id, course_id, group_no, registered_by) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (student_id, course_id) "
        "DO UPDATE SET group_no = EXCLUDED.group_no, "
        "registered_by = EXCLUDED.registered_by",
        (student_id, course_id, group_no, registered_by),
    )
    return True, f"Registered in {option['course_code']} - Group {group_no}."


def drop(student_id, course_id):
    execute(
        "DELETE FROM enrollments WHERE student_id = %s AND course_id = %s",
        (student_id, course_id),
    )

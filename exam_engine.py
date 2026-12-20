"""Exam timetable + fair proctor assignment (OR-Tools CP-SAT).

Step 1 - EXAM SCHEDULE (all 3 years together)
  Every course of the current semester gets one exam.
  Hard rules:
    E1 every exam gets exactly one exam period (day + slot)
    E2 no student has two exams at the same time:
         - courses of the same year + major (common courses included)
         - any two courses that the same student registered
           (covers irregular students taking courses from several years)
    E3 enough seats: the rooms given to an exam hold all its students
    E4 a room holds one exam per period
  Soft rule (minimised):
    S1 a year/major having two or more exams on the same day

Step 2 - PROCTORS (fair)
  Each exam room needs ceil(students in the room / students_per_proctor)
  proctors (at least 1).
  Hard rules:
    P1 each exam room gets exactly the proctors it needs
    P2 a proctor supervises one room per period
    P3 FAIRNESS: every proctor supervises the same number of exam
       sessions (if the total does not divide equally, the difference
       between any two proctors is at most 1)
  Soft rule (minimised):
    S2 a proctor supervising twice on the same day
"""
import datetime as dt
import math

from ortools.sat.python import cp_model

from db import execute, get_connection, get_setting, query


# =========================================================
# TABLES (created automatically, no database reset needed)
# =========================================================

def ensure_tables():
    execute("""
        CREATE TABLE IF NOT EXISTS proctors (
            proctor_id SERIAL PRIMARY KEY,
            name VARCHAR(100) UNIQUE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS exam_schedule (
            exam_id SERIAL PRIMARY KEY,
            course_id INT REFERENCES courses(course_id) ON DELETE CASCADE,
            exam_date DATE NOT NULL,
            slot_no INT NOT NULL,
            room_id INT REFERENCES rooms(room_id) ON DELETE CASCADE,
            students INT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS exam_proctors (
            exam_id INT REFERENCES exam_schedule(exam_id) ON DELETE CASCADE,
            proctor_id INT REFERENCES proctors(proctor_id) ON DELETE CASCADE,
            PRIMARY KEY (exam_id, proctor_id)
        );
    """)


# =========================================================
# SETTINGS
# =========================================================

DEFAULT_SLOTS = "09:00-11:00,12:00-14:00"


def exam_settings():
    start = get_setting("exam_start_date")
    return {
        "start": dt.date.fromisoformat(start) if start else dt.date.today(),
        "days": int(get_setting("exam_days", 10)),
        "slots": [s.strip() for s in get_setting("exam_slots", DEFAULT_SLOTS).split(",")
                  if s.strip()],
        "per_proctor": int(get_setting("students_per_proctor", 30)),
    }


def exam_dates(start, days):
    """`days` exam days from `start`, skipping Fridays."""
    dates, d = [], start
    while len(dates) < days:
        if d.weekday() != 4:          # 4 = Friday
            dates.append(d)
        d += dt.timedelta(days=1)
    return dates


# =========================================================
# STEP 1 - EXAM SCHEDULE
# =========================================================

def load_exams(semester):
    """One exam per course; size = registered students (or capacity)."""
    exams = query(
        "SELECT c.*, COUNT(e.student_id) AS registered FROM courses c "
        "LEFT JOIN enrollments e USING (course_id) WHERE c.semester = %s "
        "GROUP BY c.course_id ORDER BY c.year, c.major, c.course_code",
        (semester,),
    )
    for e in exams:
        e["size"] = e["registered"] or e["capacity"]
    return exams


def conflict_pairs(exams):
    """Pairs of courses whose exams must not be at the same time."""
    ids = {e["course_id"] for e in exams}
    pairs = set()

    # same year + major (common courses belong to every major of that year)
    years_with_tracks = {e["year"] for e in exams if e["major"] != "ALL"}
    cohorts = {}
    for e in exams:
        if e["major"] == "ALL" and e["year"] in years_with_tracks:
            majors = {x["major"] for x in exams
                      if x["year"] == e["year"] and x["major"] != "ALL"}
        else:
            majors = {e["major"]}
        for m in majors:
            cohorts.setdefault((e["year"], m), []).append(e["course_id"])
    for members in cohorts.values():
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                pairs.add(tuple(sorted((a, b))))

    # any two courses registered by the same student (all years)
    by_student = {}
    for r in query("SELECT student_id, course_id FROM enrollments"):
        if r["course_id"] in ids:
            by_student.setdefault(r["student_id"], []).append(r["course_id"])
    for courses in by_student.values():
        for i, a in enumerate(courses):
            for b in courses[i + 1:]:
                pairs.add(tuple(sorted((a, b))))

    return pairs, cohorts


def schedule_exams(exams, rooms, periods, days, time_limit=30):
    pairs, cohorts = conflict_pairs(exams)
    total_seats = sum(r["capacity"] for r in rooms)

    errors = []
    for e in exams:
        if e["size"] > total_seats:
            errors.append(
                f"{e['course_code']} has {e['size']} students but all rooms "
                f"together hold only {total_seats}."
            )
    for (year, major), members in cohorts.items():
        if len(members) > len(periods):
            errors.append(
                f"Year {year} {major} has {len(members)} exams but there are only "
                f"{len(periods)} exam periods. Add exam days or slots."
            )
    if errors:
        return None, errors

    model = cp_model.CpModel()
    x, y = {}, {}
    for e in exams:
        c = e["course_id"]
        for p in range(len(periods)):
            x[c, p] = model.new_bool_var(f"x{c}_{p}")
            for r in rooms:
                y[c, p, r["room_id"]] = model.new_bool_var(f"y{c}_{p}_{r['room_id']}")
                model.add_implication(y[c, p, r["room_id"]], x[c, p])
            # E3 enough seats
            model.add(
                sum(r["capacity"] * y[c, p, r["room_id"]] for r in rooms)
                >= e["size"] * x[c, p]
            )
        model.add_exactly_one(x[c, p] for p in range(len(periods)))          # E1

    for (a, b) in pairs:                                                     # E2
        for p in range(len(periods)):
            model.add(x[a, p] + x[b, p] <= 1)

    for p in range(len(periods)):                                            # E4
        for r in rooms:
            model.add_at_most_one(y[e["course_id"], p, r["room_id"]] for e in exams)

    # S1: two exams of the same year/major on one day
    same_day = []
    for (year, major), members in cohorts.items():
        for d in days:
            count = sum(x[c, p] for c in members for p in d["periods"])
            extra = model.new_int_var(0, len(members), f"sd_{year}_{major}_{d['index']}")
            model.add(extra >= count - 1)
            same_day.append(extra)

    rooms_used = sum(y.values())
    model.minimize(100 * sum(same_day) + rooms_used)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_search_workers = 8
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, [
            "No exam timetable fits. Add exam days or slots, or more rooms."
        ]

    result = []
    for e in exams:
        c = e["course_id"]
        p = next(p for p in range(len(periods)) if solver.value(x[c, p]))
        chosen = sorted(
            [r for r in rooms if solver.value(y[c, p, r["room_id"]])],
            key=lambda r: -r["capacity"],
        )
        left = e["size"]
        for r in chosen:                      # fill the biggest rooms first
            seated = min(left, r["capacity"])
            left -= seated
            if seated > 0:
                result.append({
                    "course_id": c, "period": p,
                    "room_id": r["room_id"], "students": seated,
                })
    info = {
        "status": solver.status_name(status),
        "same_day": int(sum(solver.value(v) for v in same_day)),
        "seconds": solver.wall_time,
    }
    return (result, info), []


# =========================================================
# STEP 2 - FAIR PROCTOR ASSIGNMENT
# =========================================================

def assign_proctors(rows, proctors, periods, days, per_proctor, time_limit=30):
    if not proctors:
        return None, ["Add proctors first."]

    need = [max(1, math.ceil(r["students"] / per_proctor)) for r in rows]
    total = sum(need)
    low, high = total // len(proctors), math.ceil(total / len(proctors))

    for p in range(len(periods)):
        demand = sum(n for r, n in zip(rows, need) if r["period"] == p)
        if demand > len(proctors):
            return None, [
                f"{periods[p]['label']} needs {demand} proctors but there are "
                f"only {len(proctors)}. Add proctors or exam periods."
            ]

    model = cp_model.CpModel()
    a = {}
    for i, r in enumerate(rows):
        for pr in proctors:
            a[i, pr["proctor_id"]] = model.new_bool_var(f"a{i}_{pr['proctor_id']}")
        model.add(sum(a[i, pr["proctor_id"]] for pr in proctors) == need[i])   # P1

    for p in range(len(periods)):                                               # P2
        here = [i for i, r in enumerate(rows) if r["period"] == p]
        for pr in proctors:
            model.add_at_most_one(a[i, pr["proctor_id"]] for i in here)

    loads = {}
    for pr in proctors:                                                         # P3
        load = sum(a[i, pr["proctor_id"]] for i in range(len(rows)))
        model.add(load >= low)
        model.add(load <= high)
        loads[pr["proctor_id"]] = load

    # S2: twice on the same day
    doubles = []
    for pr in proctors:
        for d in days:
            here = [i for i, r in enumerate(rows) if r["period"] in d["periods"]]
            if len(here) < 2:
                continue
            extra = model.new_int_var(0, len(here), f"dbl_{pr['proctor_id']}_{d['index']}")
            model.add(extra >= sum(a[i, pr["proctor_id"]] for i in here) - 1)
            doubles.append(extra)
    model.minimize(sum(doubles))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_search_workers = 8
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, ["Proctors cannot be shared fairly. Add proctors or exam periods."]

    chosen = {
        i: [pr["proctor_id"] for pr in proctors if solver.value(a[i, pr["proctor_id"]])]
        for i in range(len(rows))
    }
    info = {
        "status": solver.status_name(status),
        "total": total,
        "low": low,
        "high": high,
        "doubles": int(sum(solver.value(v) for v in doubles)),
        "seconds": solver.wall_time,
    }
    return (chosen, info), []


# =========================================================
# GENERATE + SAVE
# =========================================================

def generate_exams():
    ensure_tables()
    settings = exam_settings()
    semester = int(get_setting("current_semester", 1))
    rooms = query("SELECT * FROM rooms ORDER BY capacity DESC")
    proctors = query("SELECT * FROM proctors ORDER BY name")
    exams = load_exams(semester)

    if not exams:
        return {"errors": ["No courses in this semester."]}
    if not rooms:
        return {"errors": ["Add rooms first."]}
    if not settings["slots"]:
        return {"errors": ["Add at least one exam slot."]}

    dates = exam_dates(settings["start"], settings["days"])
    periods, days = [], []
    for di, date in enumerate(dates):
        day_periods = []
        for si, slot in enumerate(settings["slots"]):
            day_periods.append(len(periods))
            periods.append({"date": date, "slot_no": si + 1,
                            "label": f"{date:%a %d %b} {slot}"})
        days.append({"index": di, "periods": day_periods})

    step1, errors = schedule_exams(exams, rooms, periods, days)
    if errors:
        return {"errors": errors}
    rows, exam_info = step1

    step2, errors = assign_proctors(rows, proctors, periods, days,
                                    settings["per_proctor"])
    if errors:
        return {"errors": errors}
    chosen, proctor_info = step2

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM exam_schedule")
    for i, r in enumerate(rows):
        p = periods[r["period"]]
        cur.execute(
            "INSERT INTO exam_schedule (course_id, exam_date, slot_no, room_id, students) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING exam_id",
            (r["course_id"], p["date"], p["slot_no"], r["room_id"], r["students"]),
        )
        exam_id = cur.fetchone()[0]
        for pid in chosen[i]:
            cur.execute("INSERT INTO exam_proctors VALUES (%s, %s)", (exam_id, pid))
    conn.commit()
    cur.close()
    conn.close()

    return {
        "errors": [],
        "exams": len(exams),
        "rooms_used": len(rows),
        "periods": len(periods),
        "exam_info": exam_info,
        "proctor_info": proctor_info,
    }


# =========================================================
# READ
# =========================================================

def exam_rows():
    ensure_tables()
    rows = query("""
        SELECT x.exam_id, x.exam_date, x.slot_no, x.students,
               c.course_id, c.course_code, c.course_name, c.year, c.major,
               r.room_name,
               COALESCE(STRING_AGG(p.name, ', ' ORDER BY p.name), '') AS proctors
        FROM exam_schedule x
        JOIN courses c ON c.course_id = x.course_id
        JOIN rooms r ON r.room_id = x.room_id
        LEFT JOIN exam_proctors ep ON ep.exam_id = x.exam_id
        LEFT JOIN proctors p ON p.proctor_id = ep.proctor_id
        GROUP BY x.exam_id, c.course_id, r.room_name
        ORDER BY x.exam_date, x.slot_no, c.course_code, r.room_name
    """)
    slots = exam_settings()["slots"]
    for r in rows:
        r["time"] = slots[r["slot_no"] - 1] if r["slot_no"] <= len(slots) else f"Slot {r['slot_no']}"
    return rows


def proctor_loads():
    ensure_tables()
    return query("""
        SELECT p.name, COUNT(ep.exam_id) AS sessions,
               COUNT(DISTINCT x.exam_date) AS days
        FROM proctors p
        LEFT JOIN exam_proctors ep ON ep.proctor_id = p.proctor_id
        LEFT JOIN exam_schedule x ON x.exam_id = ep.exam_id
        GROUP BY p.proctor_id ORDER BY p.name
    """)


def student_exams(student_id):
    ensure_tables()
    rows = query("""
        SELECT x.exam_date, x.slot_no, c.course_code, c.course_name,
               STRING_AGG(r.room_name, ', ') AS rooms
        FROM exam_schedule x
        JOIN enrollments e ON e.course_id = x.course_id AND e.student_id = %s
        JOIN courses c ON c.course_id = x.course_id
        JOIN rooms r ON r.room_id = x.room_id
        GROUP BY x.exam_date, x.slot_no, c.course_code, c.course_name
        ORDER BY x.exam_date, x.slot_no
    """, (student_id,))
    slots = exam_settings()["slots"]
    for r in rows:
        r["time"] = slots[r["slot_no"] - 1] if r["slot_no"] <= len(slots) else f"Slot {r['slot_no']}"
    return rows
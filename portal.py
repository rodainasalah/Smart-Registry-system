"""Smart University Registry - Login Portal (admin + student).

Run with the Run button in VS Code (or: streamlit run portal.py).
First run setup_database.py once to create the tables.
"""
import pandas as pd
import streamlit as st

import registration_rules as rules
import timetable_engine as T
import exam_engine as X
from db import execute, get_setting, hash_password, query, set_setting

st.set_page_config(
    page_title="Smart University Registry",
    page_icon="🎓",
    layout="wide",
)

if "user" not in st.session_state:
    st.session_state.user = None


# =========================================================
# SMALL HELPERS
# =========================================================

def logout():
    st.session_state.user = None
    st.rerun()


def group_label(group):
    text = (
        f"G{group['group_no']} · {group['times_text'] or 'no times'} · "
        f"{group['free']}/{group['size']} seats"
    )
    if group["clash"]:
        text += f" · ⚠️ {group['clash']}"
    return text


def pick_group(course, key, busy=None, default=None):
    """Dropdown of the course's groups with their times.

    Full groups are hidden. Groups that clash are shown with a warning.
    """
    groups = rules.groups_for_course(course, busy)
    current = course.get("registered_group")
    choices = [g for g in groups if g["free"] > 0 or g["group_no"] == current]

    if not choices:
        st.caption("All groups are full")
        return None

    wanted = current or default
    index = next(
        (i for i, g in enumerate(choices) if g["group_no"] == wanted),
        next((i for i, g in enumerate(choices) if not g["clash"]), 0),
    )

    chosen = st.selectbox(
        "Group",
        choices,
        index=index,
        format_func=group_label,
        key=key,
        label_visibility="collapsed",
    )
    return chosen["group_no"]


def show_status_table(options):
    """Courses that cannot be registered, with the reason."""
    blocked = [c for c in options if not c["can_register"]]
    if not blocked:
        return
    with st.expander(f"🔒 Not available this semester ({len(blocked)})"):
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Code": c["course_code"],
                        "Course": c["course_name"],
                        "Year": c["year"],
                        "Reason": c["reason"],
                    }
                    for c in blocked
                ]
            ),
            hide_index=True,
            width="stretch",
        )


def show_registered(student_id, allow_drop=True, key_prefix="drop"):
    rows = query(
        "SELECT c.course_id, c.course_code, c.course_name, c.credit_hours, "
        "e.group_no, e.registered_by FROM enrollments e "
        "JOIN courses c USING (course_id) WHERE e.student_id = %s "
        "ORDER BY c.course_code",
        (student_id,),
    )
    total = sum(r["credit_hours"] for r in rows)
    max_credits = int(get_setting("max_credits", 21))

    st.subheader(f"Registered courses · {total} / {max_credits} credit hours")

    if not rows:
        st.info("No courses registered yet.")
        return

    for r in rows:
        col1, col2 = st.columns([6, 1])
        col1.write(
            f"**{r['course_code']}** {r['course_name']} · "
            f"Group {r['group_no']} · {r['credit_hours']} cr "
            f"· added by {r['registered_by']}"
        )
        if allow_drop and col2.button(
            "Drop", key=f"{key_prefix}_{student_id}_{r['course_id']}"
        ):
            rules.drop(student_id, r["course_id"])
            st.rerun()


def registration_form(student_id, registered_by, key_prefix):
    """List of courses the student may register, each with a group picker."""
    if not rules.registration_open():
        st.info(
            "🕒 Registration opens after the admin publishes the timetable."
        )
        return

    options = rules.course_options(student_id)
    allowed = [c for c in options if c["can_register"]]

    labels = {
        "retake": "🔁 Retake",
        "missing": "📌 Missing",
        "current": "🆕 This year",
    }

    st.subheader("Available courses")

    if not allowed:
        st.info("No courses available to register this semester.")

    for course in allowed:
        col1, col2, col3 = st.columns([3, 4, 1])
        col1.write(
            f"**{course['course_code']}** {course['course_name']}  \n"
            f"{labels[course['status']]} · {course['credit_hours']} cr"
            + (
                f" · ✅ Group {course['registered_group']}"
                if course["registered_group"]
                else ""
            )
        )
        with col2:
            group_no = pick_group(
                course,
                key=f"{key_prefix}_g_{student_id}_{course['course_id']}",
                busy=rules.student_busy(student_id, ignore_course=course["course_id"]),
            )
        button_text = "Change" if course["registered_group"] else "Register"
        if group_no and col3.button(
            button_text,
            key=f"{key_prefix}_r_{student_id}_{course['course_id']}",
        ):
            ok, message = rules.register(
                student_id, course["course_id"], group_no, registered_by
            )
            if ok:
                st.success(message)
                st.rerun()
            else:
                st.error(message)

    show_status_table(options)


# =========================================================
# LOGIN PAGE
# =========================================================

def login_page():
    st.title("🎓 Smart University Registry")
    st.caption("Log in to continue")

    role = st.radio("I am a", ["Student", "Admin"], horizontal=True)

    with st.form("login"):
        if role == "Student":
            username = st.text_input("Student ID")
        else:
            username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in", type="primary")

    if not submitted:
        if role == "Student":
            st.caption("First login: your password is your student ID.")
        return

    if role == "Admin":
        rows = query(
            "SELECT admin_id, username FROM admins "
            "WHERE username = %s AND password_hash = %s",
            (username.strip(), hash_password(password)),
        )
        if rows:
            st.session_state.user = {
                "role": "admin",
                "id": rows[0]["admin_id"],
                "name": rows[0]["username"],
            }
            st.rerun()
        st.error("Wrong username or password.")

    else:
        if not username.strip().isdigit():
            st.error("Student ID must be a number.")
            return
        rows = query(
            "SELECT student_id, name FROM students "
            "WHERE student_id = %s AND password_hash = %s",
            (int(username.strip()), hash_password(password)),
        )
        if rows:
            st.session_state.user = {
                "role": "student",
                "id": rows[0]["student_id"],
                "name": rows[0]["name"],
            }
            st.rerun()
        st.error("Wrong student ID or password.")


# =========================================================
# STUDENT PAGE  (login redirects here)
# =========================================================

def student_page(user):
    student_id = user["id"]
    student = rules.load_student(student_id)
    semester = get_setting("current_semester", "1")

    st.sidebar.write(f"👤 **{user['name']}**")
    st.sidebar.write(
        f"ID {student_id} · Year {student['year']} · "
        f"{T.MAJORS.get(student['major'], student['major'])}"
    )
    if st.sidebar.button("Log out"):
        logout()

    st.title("📝 Course Registration")
    kind = "Irregular" if rules.is_irregular(student_id) else "Regular"
    st.caption(f"Semester {semester} · {kind} student")

    if kind == "Irregular" and rules.registration_open():
        plan, total = rules.generate_plan(student_id)
        suggested = [
            f"{p['course_code']} G{p['suggested_group']}"
            for p in plan if p["suggested"]
        ]
        st.info(
            "🤖 AI recommended plan for you (clash-free, retakes first): "
            + (", ".join(suggested) if suggested else "none")
            + f" · {total} credit hours"
        )
        skipped = [p for p in plan if not p["suggested"]]
        if skipped:
            with st.expander("Why some courses are not recommended"):
                for p in skipped:
                    st.write(f"- **{p['course_code']}**: {p['note']}")

    tab1, tab2, tab3, tab4 = st.tabs(
        ["📝 Register", "📅 My Timetable", "📝 My Exams", "📚 Study Plan"]
    )

    with tab3:
        exams = X.student_exams(student_id)
        if not exams:
            st.info("No exams yet: register your courses, then the admin "
                    "publishes the exam timetable.")
        else:
            st.dataframe(
                pd.DataFrame([{
                    "Date": e["exam_date"].strftime("%a %d %b %Y"),
                    "Time": e["time"],
                    "Code": e["course_code"],
                    "Course": e["course_name"],
                    "Room": e["rooms"],
                } for e in exams]),
                hide_index=True,
                width="stretch",
            )

    with tab4:
        st.dataframe(
            pd.DataFrame(rules.study_plan(student_id)),
            hide_index=True,
            width="stretch",
        )

    with tab1:
        registration_form(student_id, "student", "stu")
        st.markdown("---")
        show_registered(student_id, key_prefix="stu_drop")

    with tab2:
        entries = T.student_entries(student_id)
        if entries is None:
            st.info("The timetable has not been published yet.")
        elif not entries:
            st.info("You have no classes in the published timetable yet.")
        else:
            student = rules.load_student(student_id)
            title = f"{student['name']} · {student_id}"
            subtitle = (
                f"Year {student['year']} · "
                f"{T.MAJORS.get(student['major'], student['major'])} · "
                f"Semester {get_setting('current_semester', '1')}"
            )
            st.html(T.week_html(entries, title, subtitle))
            st.download_button(
                "🖨️ Download my timetable (open and print)",
                T.week_html_page(entries, title, subtitle),
                file_name=f"timetable_{student_id}.html",
                mime="text/html",
            )

    with st.sidebar.expander("Change password"):
        new_password = st.text_input("New password", type="password")
        if st.button("Save password"):
            if len(new_password) < 6:
                st.error("At least 6 characters.")
            else:
                execute(
                    "UPDATE students SET password_hash = %s WHERE student_id = %s",
                    (hash_password(new_password), student_id),
                )
                st.success("Password changed.")


# =========================================================
# ADMIN PAGES
# =========================================================

def student_picker(key, only_irregular=False):
    students = query("SELECT student_id, name, year FROM students ORDER BY name")
    if only_irregular:
        students = [s for s in students if rules.is_irregular(s["student_id"])]
    if not students:
        st.info("No students found.")
        return None
    chosen = st.selectbox(
        "Student",
        students,
        format_func=lambda s: f"{s['student_id']} - {s['name']} (Year {s['year']})",
        key=key,
    )
    return chosen["student_id"]


def import_students(df):
    """Add or update students from an uploaded table.

    Returns (number added, list of skipped row numbers).
    """
    added, skipped = 0, []
    for i, row in df.iterrows():
        try:
            sid = int(row["student_id"])
            name = str(row["name"]).strip()
            year = int(row["year"])
            major = str(row.get("major", "ALL")).strip().upper()
            if major in ("", "NAN", "NONE"):
                major = "ALL"
            if not name or name.lower() == "nan" or year not in (1, 2, 3, 4):
                raise ValueError
            if major not in T.MAJORS:
                raise ValueError
            if year != 3:
                major = "ALL"  # majors are only for Year 3 students
            password = row.get("password")
            if password is None or pd.isna(password) or str(password).strip() == "":
                password = sid
            execute(
                "INSERT INTO students (student_id, name, year, major, password_hash) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (student_id) DO UPDATE SET name = EXCLUDED.name, "
                "year = EXCLUDED.year, major = EXCLUDED.major",
                (sid, name, year, major, hash_password(password)),
            )
            added += 1
        except (ValueError, TypeError):
            skipped.append(i + 2)  # +2 = row number in the file
    return added, skipped


def admin_students():
    st.header("👥 Students")

    # ---------- upload CSV / Excel ----------
    st.subheader("Upload students (CSV or Excel)")
    st.caption(
        "Columns needed: student_id, name, year. Optional: major "
        "(AI, FIN, MED, only for Year 3; ignored for other years) and password "
        "(if empty, the password is the student ID)."
    )
    file = st.file_uploader("Choose file", type=["csv", "xlsx", "xls"])

    if file is not None:
        if file.name.endswith(".csv"):
            df = pd.read_csv(file)
        else:
            df = pd.read_excel(file)

        df.columns = [str(c).strip().lower().replace(" ", "_") for c in df.columns]
        st.dataframe(df.head(20), hide_index=True, width="stretch")

        missing = {"student_id", "name", "year"} - set(df.columns)
        if missing:
            st.error("Missing columns: " + ", ".join(sorted(missing)))
        elif st.button("Import students", type="primary"):
            added, skipped = import_students(df)
            st.success(f"{added} students imported or updated.")
            if skipped:
                st.warning(f"Skipped rows (bad data): {skipped}")

    # ---------- add one student ----------
    st.markdown("---")
    st.subheader("Add a student manually")
    with st.form("add_student", clear_on_submit=True):
        col1, col2, col3, col4 = st.columns([2, 3, 1, 2])
        sid = col1.text_input("Student ID")
        name = col2.text_input("Full name")
        year = col3.selectbox("Year", [1, 2, 3, 4])
        major = col4.selectbox(
            "Major",
            list(T.MAJORS),
            format_func=lambda m: "No major yet" if m == "ALL" else T.MAJORS[m],
            help="Majors are only for Year 3 students.",
        )
        if st.form_submit_button("➕ Add student", type="primary"):
            if not sid.strip().isdigit() or not name.strip():
                st.error("Enter a numeric ID and a name.")
            elif year != 3 and major != "ALL":
                st.error("Majors are only for Year 3 students. Choose 'No major yet'.")
            elif query("SELECT 1 FROM students WHERE student_id = %s", (int(sid),)):
                st.warning("This student ID already exists.")
            else:
                execute(
                    "INSERT INTO students (student_id, name, year, major, "
                    "password_hash) VALUES (%s, %s, %s, %s, %s)",
                    (int(sid), name.strip(), year, major, hash_password(sid.strip())),
                )
                st.success(f"{name} added. Password = student ID.")

    # ---------- list ----------
    st.markdown("---")
    students = query(
        "SELECT student_id, name, year, major FROM students ORDER BY year, major, name"
    )
    st.subheader(f"All students ({len(students)})")
    if students:
        table = pd.DataFrame(students)
        table["type"] = [
            "Irregular" if rules.is_irregular(s["student_id"]) else "Regular"
            for s in students
        ]
        st.dataframe(table, hide_index=True, width="stretch")

        st.markdown("---")
        st.subheader("📚 Study plan (subjects needed for Years 1-3)")
        plan_student = student_picker("study_plan_pick")
        if plan_student:
            st.dataframe(
                pd.DataFrame(rules.study_plan(plan_student)),
                hide_index=True,
                width="stretch",
            )

        st.markdown("---")
        to_delete = student_picker("delete_student_pick")
        if st.button("🗑️ Delete selected student"):
            execute("DELETE FROM students WHERE student_id = %s", (to_delete,))
            st.rerun()


def admin_courses():
    st.header("📚 Courses & Prerequisites")

    professors = query("SELECT professor_id, name FROM professors ORDER BY name")
    courses = query("SELECT * FROM courses ORDER BY year, semester, major, course_code")

    # ---------- add course ----------
    with st.form("add_course", clear_on_submit=True):
        st.subheader("Add a course")
        col1, col2 = st.columns([1, 3])
        code = col1.text_input("Code", placeholder="AML206")
        name = col2.text_input("Name", placeholder="Applied Machine Learning")

        col1, col2, col3, col4 = st.columns(4)
        year = col1.selectbox("Year", [1, 2, 3, 4])
        semester = col2.selectbox("Semester", [1, 2])
        credits = col3.number_input("Credit hours", 1, 6, 3)
        capacity = col4.number_input(
            "Capacity (fallback)", min_value=1, value=45, step=1,
            help="Used only if no student count is set in 👥 Students & Groups.",
        )

        col1, col2, col3 = st.columns(3)
        lecture_sessions = col1.number_input(
            "Lectures per WEEK (90 min)", 0, 6, 1,
            help="Weekly, not per semester. 1 per week = about 14 lectures in the semester.",
        )
        tutorial_sessions = col2.number_input("Tutorials per WEEK (90 min)", 0, 6, 1)
        requires_lab = col3.checkbox("Tutorials need a lab")
        tutorials_by_professor = col3.checkbox(
            "Professor also teaches the tutorials",
            help="Leave unticked if a teaching assistant gives the tutorials.",
        )
        col1, col2 = st.columns(2)
        major = col1.selectbox(
            "Major",
            list(T.MAJORS),
            format_func=lambda m: "Common (all majors)" if m == "ALL" else T.MAJORS[m],
            help="Majors are only for Year 3 courses.",
        )
        professor = col2.selectbox(
            "Professor",
            [None] + professors,
            format_func=lambda p: "- none -" if p is None else p["name"],
        )

        prereq_choices = st.multiselect(
            "Prerequisites (must be PASSED first)",
            courses,
            format_func=lambda c: f"{c['course_code']} - {c['course_name']}",
        )

        if st.form_submit_button("➕ Add course", type="primary"):
            code = code.strip().upper()
            if not code or not name.strip():
                st.error("Code and name are required.")
            elif year != 3 and major != "ALL":
                st.error("Majors are only for Year 3. Choose 'Common (all majors)'.")
            elif query("SELECT 1 FROM courses WHERE course_code = %s", (code,)):
                st.warning("A course with this code already exists.")
            else:
                execute(
                    "INSERT INTO courses (course_code, course_name, year, semester, "
                    "credit_hours, capacity, requires_lab, lecture_sessions, "
                    "tutorial_sessions, professor_id, major, tutorials_by_professor) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        code, name.strip(), year, semester, int(credits),
                        int(capacity), requires_lab, int(lecture_sessions),
                        int(tutorial_sessions),
                        professor["professor_id"] if professor else None,
                        major, tutorials_by_professor,
                    ),
                )
                new_id = query(
                    "SELECT course_id FROM courses WHERE course_code = %s", (code,)
                )[0]["course_id"]
                for p in prereq_choices:
                    execute(
                        "INSERT INTO prerequisites VALUES (%s, %s)",
                        (new_id, p["course_id"]),
                    )
                st.success(f"{code} added.")
                st.rerun()

    # ---------- edit prerequisites ----------
    st.markdown("---")
    st.subheader("Edit prerequisites")
    if courses:
        course = st.selectbox(
            "Course",
            courses,
            format_func=lambda c: f"{c['course_code']} - {c['course_name']}",
            key="edit_prereq_course",
        )
        current_ids = {
            r["prerequisite_id"]
            for r in query(
                "SELECT prerequisite_id FROM prerequisites WHERE course_id = %s",
                (course["course_id"],),
            )
        }
        others = [c for c in courses if c["course_id"] != course["course_id"]]
        new_prereqs = st.multiselect(
            "Must pass first",
            others,
            default=[c for c in others if c["course_id"] in current_ids],
            format_func=lambda c: f"{c['course_code']} - {c['course_name']}",
            key=f"prereq_edit_{course['course_id']}",
        )
        col1, col2 = st.columns(2)
        if col1.button("💾 Save prerequisites"):
            execute(
                "DELETE FROM prerequisites WHERE course_id = %s",
                (course["course_id"],),
            )
            for p in new_prereqs:
                execute(
                    "INSERT INTO prerequisites VALUES (%s, %s)",
                    (course["course_id"], p["course_id"]),
                )
            st.success("Prerequisites saved.")
            st.rerun()
        if col2.button("🗑️ Delete this course"):
            execute("DELETE FROM courses WHERE course_id = %s", (course["course_id"],))
            st.rerun()

    # ---------- list ----------
    st.markdown("---")
    st.subheader(f"All courses ({len(courses)})")
    prof_names = {p["professor_id"]: p["name"] for p in professors}
    room_list = query("SELECT capacity, is_lab FROM rooms")
    counts = T.student_counts()
    prereq_text = {}
    for r in query(
        "SELECT p.course_id, c.course_code FROM prerequisites p "
        "JOIN courses c ON c.course_id = p.prerequisite_id"
    ):
        prereq_text.setdefault(r["course_id"], []).append(r["course_code"])

    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Code": c["course_code"],
                    "Course": c["course_name"],
                    "Year": c["year"],
                    "Major": T.MAJORS.get(c["major"], c["major"]),
                    "Semester": c["semester"],
                    "Credits": c["credit_hours"],
                    "Students": T.course_students(c, counts),
                    "Lectures/wk": c["lecture_sessions"],
                    "Tutorials/wk": c["tutorial_sessions"],
                    "Lab": "Yes" if c["requires_lab"] else "No",
                    "Professor": prof_names.get(c["professor_id"], "-"),
                    "Tutorials by": "Professor" if c["tutorials_by_professor"] else "TA",
                    "Groups": T.group_plan(c, room_list, counts)[0],
                    "Prerequisites": ", ".join(prereq_text.get(c["course_id"], [])),
                }
                for c in courses
            ]
        ),
        hide_index=True,
        width="stretch",
    )


def admin_rooms():
    st.subheader("🏫 Rooms")
    st.caption(
        "Enter any room and its real number of seats. Group size = the biggest "
        "room of the right type (labs for lab courses, halls for the rest), so "
        "adding a bigger room means fewer, larger groups."
    )

    with st.form("add_room", clear_on_submit=True):
        col1, col2, col3 = st.columns([3, 2, 1])
        name = col1.text_input("Room name", placeholder="Example: Main Hall")
        capacity = col2.number_input(
            "Number of seats",
            min_value=1,
            value=None,
            step=1,
            placeholder="Example: 120",
        )
        is_lab = col3.checkbox("Lab")
        if st.form_submit_button("➕ Add room", type="primary"):
            if not name.strip():
                st.error("Room name is required.")
            elif capacity is None:
                st.error("Enter the number of seats.")
            elif query(
                "SELECT 1 FROM rooms WHERE LOWER(room_name) = LOWER(%s)",
                (name.strip(),),
            ):
                st.warning("Room already exists.")
            else:
                execute(
                    "INSERT INTO rooms (room_name, capacity, is_lab) VALUES (%s, %s, %s)",
                    (name.strip(), int(capacity), is_lab),
                )
                st.rerun()

    st.markdown("---")
    rooms = query("SELECT * FROM rooms ORDER BY is_lab, room_name")
    if not rooms:
        st.info("No rooms have been added yet.")

    for room in rooms:
        col1, col2, col3, col4 = st.columns([4, 2, 1, 1])
        col1.write(
            f"**{room['room_name']}** · {'Lab' if room['is_lab'] else 'Hall'}"
        )
        seats = col2.number_input(
            "Seats",
            min_value=1,
            value=int(room["capacity"]),
            step=1,
            key=f"room_cap_{room['room_id']}",
            label_visibility="collapsed",
        )
        if col3.button("Save", key=f"room_save_{room['room_id']}"):
            execute(
                "UPDATE rooms SET capacity = %s WHERE room_id = %s",
                (int(seats), room["room_id"]),
            )
            st.rerun()
        if col4.button("Delete", key=f"room_del_{room['room_id']}"):
            execute("DELETE FROM rooms WHERE room_id = %s", (room["room_id"],))
            st.rerun()

    if query("SELECT 1 FROM timetable_runs LIMIT 1"):
        st.caption(
            "Changed rooms? Generate and publish the timetable again so the "
            "groups and room choices use the new seats."
        )


def admin_results():
    st.header("📊 Results (Passed / Failed)")
    st.caption(
        "Prerequisites and the irregular plan are based on these results."
    )
    student_id = student_picker("results_student")
    if student_id is None:
        return

    student = rules.load_student(student_id)
    courses = query(
        "SELECT * FROM courses WHERE year <= %s ORDER BY year, semester, course_code",
        (student["year"],),
    )
    results = {
        r["course_id"]: r["status"]
        for r in query(
            "SELECT course_id, status FROM results WHERE student_id = %s",
            (student_id,),
        )
    }

    choices = ["Not taken", "Passed", "Failed"]
    new_values = {}

    for c in courses:
        col1, col2 = st.columns([4, 2])
        col1.write(f"**{c['course_code']}** {c['course_name']} · Y{c['year']} S{c['semester']}")
        current = results.get(c["course_id"], "Not taken")
        new_values[c["course_id"]] = col2.selectbox(
            "Result",
            choices,
            index=choices.index(current),
            key=f"res_{student_id}_{c['course_id']}",
            label_visibility="collapsed",
        )

    if st.button("💾 Save results", type="primary"):
        for course_id, value in new_values.items():
            if value == "Not taken":
                execute(
                    "DELETE FROM results WHERE student_id = %s AND course_id = %s",
                    (student_id, course_id),
                )
            else:
                execute(
                    "INSERT INTO results VALUES (%s, %s, %s) "
                    "ON CONFLICT (student_id, course_id) "
                    "DO UPDATE SET status = EXCLUDED.status",
                    (student_id, course_id, value),
                )
        st.success("Results saved.")


def admin_register():
    st.header("🧾 Register a student manually")
    st.caption("Prerequisites are still checked; locked courses cannot be added.")
    student_id = student_picker("register_student")
    if student_id is None:
        return
    registration_form(student_id, "admin", "adm")
    st.markdown("---")
    show_registered(student_id, key_prefix="adm_drop")


def admin_irregular():
    st.header("🔁 Irregular Students · AI Recommendation")
    st.caption(
        "🤖 The AI recommender (OR-Tools CP-SAT) picks the best set of courses "
        "AND groups from the published timetable: no time clashes, free seats, "
        "within the credit limit, retakes first, and courses that unlock "
        "others get extra priority. Locked courses (prerequisite not passed) "
        "are never offered. The admin can change any choice before registering."
    )

    student_id = student_picker("irregular_student", only_irregular=True)
    if student_id is None:
        return
    if not rules.registration_open():
        st.info("Publish a timetable first: the AI picks groups by their times.")
        return

    default_max = int(get_setting("max_credits", 21))
    max_credits = st.number_input(
        "Max credit hours for this student",
        min_value=1,
        max_value=30,
        value=default_max,
        key=f"irr_max_{student_id}",
    )

    plan, total = rules.generate_plan(student_id, max_credits)
    st.write(f"🤖 Recommended load: **{total} credit hours**")

    labels = {"retake": "🔁 Retake", "missing": "📌 Missing", "current": "🆕 This year"}
    selected = []

    for course in plan:
        col1, col2, col3 = st.columns([1, 4, 5])
        take = col1.checkbox(
            "Take",
            value=course["suggested"],
            key=f"irr_take_{student_id}_{course['course_id']}_{max_credits}",
            label_visibility="collapsed",
        )
        col2.write(
            f"**{course['course_code']}** {course['course_name']} · "
            f"{labels[course['status']]} · {course['credit_hours']} cr  \n"
            + (f"🤖 _{course['why']}_" if course["suggested"]
               else f"⚠️ _{course['note']}_")
        )
        with col3:
            group_no = pick_group(
                course,
                key=f"irr_g_{student_id}_{course['course_id']}_{max_credits}",
                default=course["suggested_group"],
            )
        if take and group_no:
            selected.append((course, group_no))

    chosen_credits = sum(c["credit_hours"] for c, _ in selected)
    st.write(f"Selected: **{chosen_credits} / {max_credits} credit hours**")

    if st.button("💾 Register selected courses for this student", type="primary"):
        if chosen_credits > max_credits:
            st.error("Selected courses are above the credit limit.")
        else:
            # start clean, then register the ticked ones one by one
            # (each one is checked for prerequisites, seats and clashes)
            for course in plan:
                if course["registered_group"]:
                    rules.drop(student_id, course["course_id"])
            for course, group_no in selected:
                ok, message = rules.register(
                    student_id, course["course_id"], group_no, "admin", max_credits
                )
                (st.success if ok else st.error)(message)

    show_status_table(rules.course_options(student_id))
    st.markdown("---")
    show_registered(student_id, key_prefix="irr_drop")


def admin_professors():
    st.subheader("👨‍🏫 Professors")

    professor_name = st.text_input(
        "Professor Name",
        placeholder="Example: Dr. Ahmed Hassan",
    )

    if st.button("➕ Add Professor", type="primary"):
        cleaned_name = professor_name.strip()

        if not cleaned_name:
            st.error("Please enter a professor name.")
        elif query(
            "SELECT 1 FROM professors WHERE LOWER(name) = LOWER(%s)",
            (cleaned_name,),
        ):
            st.warning("This professor already exists.")
        else:
            execute("INSERT INTO professors (name) VALUES (%s)", (cleaned_name,))
            st.success(f"{cleaned_name} added successfully.")
            st.rerun()

    st.markdown("---")
    st.subheader("📚 Assign courses to professors")
    st.caption(
        "Every course needs a professor (who gives its lectures). Pick a "
        "professor and tick the courses they teach."
    )
    all_profs = query("SELECT professor_id, name FROM professors ORDER BY name")
    all_courses = query(
        "SELECT course_id, course_code, course_name, year, semester, professor_id "
        "FROM courses ORDER BY year, semester, course_code"
    )
    if all_profs and all_courses:
        prof = st.selectbox(
            "Professor",
            all_profs,
            format_func=lambda p: p["name"],
            key="assign_prof",
        )
        names = {p["professor_id"]: p["name"] for p in all_profs}

        def course_label(c):
            owner = names.get(c["professor_id"])
            text = f"{c['course_code']} - {c['course_name']} (Y{c['year']} S{c['semester']})"
            if owner and c["professor_id"] != prof["professor_id"]:
                text += f" · now: {owner}"
            return text

        teaches = st.multiselect(
            "Courses taught by this professor",
            all_courses,
            default=[c for c in all_courses if c["professor_id"] == prof["professor_id"]],
            format_func=course_label,
            key=f"assign_courses_{prof['professor_id']}",
        )
        if st.button("💾 Save course assignment", type="primary"):
            chosen = {c["course_id"] for c in teaches}
            for c in all_courses:
                if c["course_id"] in chosen:
                    execute(
                        "UPDATE courses SET professor_id = %s WHERE course_id = %s",
                        (prof["professor_id"], c["course_id"]),
                    )
                elif c["professor_id"] == prof["professor_id"]:
                    execute(
                        "UPDATE courses SET professor_id = NULL WHERE course_id = %s",
                        (c["course_id"],),
                    )
            st.success(f"Courses saved for {prof['name']}.")
            st.rerun()

        missing = [c["course_code"] for c in all_courses if c["professor_id"] is None]
        if missing:
            st.warning("Courses without a professor: " + ", ".join(missing))
        else:
            st.caption("✅ Every course has a professor.")

    st.markdown("---")
    professors = query(
        "SELECT p.professor_id, p.name, COUNT(c.course_id) AS courses, "
        "COALESCE(SUM(c.lecture_sessions), 0) AS lectures "
        "FROM professors p LEFT JOIN courses c USING (professor_id) "
        "GROUP BY p.professor_id ORDER BY p.name"
    )

    if not professors:
        st.info("No professors have been added yet.")

    for professor in professors:
        col1, col2 = st.columns([5, 1])
        col1.write(
            f"**{professor['name']}** · {professor['courses']} course(s) · "
            f"{professor['lectures']} lecture(s) per week per group"
        )
        if col2.button("Delete", key=f"del_prof_{professor['professor_id']}"):
            execute(
                "DELETE FROM professors WHERE professor_id = %s",
                (professor["professor_id"],),
            )
            st.rerun()


def admin_availability():
    st.subheader("🕐 Professor Availability & Preferences")

    professors = query("SELECT professor_id, name FROM professors ORDER BY name")
    if not professors:
        st.warning("Add at least one professor first.")
        return

    professor = st.selectbox(
        "Select Professor",
        professors,
        format_func=lambda p: p["name"],
    )
    pid = professor["professor_id"]

    # weekly sessions this professor teaches = per group x number of groups
    room_list = query("SELECT capacity, is_lab FROM rooms")
    my_courses = query(
        "SELECT * FROM courses WHERE professor_id = %s AND semester = %s",
        (pid, int(get_setting("current_semester", 1))),
    )
    lectures = {
        "courses": len(my_courses),
        "n": sum(
            T.group_plan(c, room_list)[0] * (
                c["lecture_sessions"]
                + (c["tutorial_sessions"] if c["tutorials_by_professor"] else 0)
            )
            for c in my_courses
        ),
    }

    saved = {
        (r["day"], r["slot_id"]): r["status"]
        for r in query(
            "SELECT day, slot_id, status FROM professor_availability "
            "WHERE professor_id = %s",
            (pid,),
        )
    }

    # load the saved choice into the checkboxes once per professor
    loaded_key = f"avail_loaded_{pid}"
    if loaded_key not in st.session_state:
        for day in T.DAYS:
            for slot in T.SLOTS:
                pair = (day, slot["id"])
                st.session_state[f"avail_{pid}_{day}_{slot['id']}"] = (
                    saved.get(pair) != "unavailable"
                )
                st.session_state[f"pref_{pid}_{day}_{slot['id']}"] = (
                    saved.get(pair) == "preferred"
                )
        st.session_state[loaded_key] = True

    st.info(
        "Tick the periods when the professor **can teach**. The optimizer "
        "places their lectures only inside these periods; you do NOT need to "
        "tick one box per lecture.  \n"
        "**Preferred** (optional): periods the professor likes best.  \n"
        f"This semester {professor['name']} teaches **{lectures['n']} session(s) "
        f"per week** ({lectures['courses']} course(s) × their groups); tutorials "
        "are given by teaching assistants unless the course says otherwise."
    )

    col1, col2, col3 = st.columns(3)
    if col1.button("✅ Select all available", key=f"all_{pid}"):
        for day in T.DAYS:
            for slot in T.SLOTS:
                st.session_state[f"avail_{pid}_{day}_{slot['id']}"] = True
        st.rerun()
    if col2.button("🧹 Clear all", key=f"clear_{pid}"):
        for day in T.DAYS:
            for slot in T.SLOTS:
                st.session_state[f"avail_{pid}_{day}_{slot['id']}"] = False
                st.session_state[f"pref_{pid}_{day}_{slot['id']}"] = False
        st.rerun()
    if col3.button("⭐ Clear preferences", key=f"clear_pref_{pid}"):
        for day in T.DAYS:
            for slot in T.SLOTS:
                st.session_state[f"pref_{pid}_{day}_{slot['id']}"] = False
        st.rerun()

    availability, preferences = [], []

    for day in T.DAYS:
        st.markdown(f"#### {day}")
        columns = st.columns(len(T.SLOTS))
        for index, slot in enumerate(T.SLOTS):
            pair = (day, slot["id"])
            with columns[index]:
                st.caption(f"{slot['start']}-{slot['end']}")
                available = st.checkbox(
                    "Available", key=f"avail_{pid}_{day}_{slot['id']}"
                )
                preferred = st.checkbox(
                    "Preferred", key=f"pref_{pid}_{day}_{slot['id']}"
                )
            if available:
                availability.append(pair)
            if preferred:
                preferences.append(pair)

    st.caption(
        f"Selected: {len(availability)} available period(s), "
        f"{len(preferences)} preferred · needed: at least {lectures['n']}"
    )

    if st.button("💾 Save Professor Availability", type="primary"):
        if any(pair not in availability for pair in preferences):
            st.error("A preferred period must also be marked as available.")
        elif len(availability) < lectures["n"]:
            st.error(
                f"{professor['name']} gives {lectures['n']} lectures per week, "
                f"so at least {lectures['n']} available periods are needed "
                f"(only {len(availability)} selected)."
            )
        else:
            execute(
                "DELETE FROM professor_availability WHERE professor_id = %s",
                (pid,),
            )
            for day in T.DAYS:
                for slot in T.SLOTS:
                    pair = (day, slot["id"])
                    status = None
                    if pair not in availability:
                        status = "unavailable"
                    elif pair in preferences:
                        status = "preferred"
                    if status:
                        execute(
                            "INSERT INTO professor_availability "
                            "VALUES (%s, %s, %s, %s)",
                            (pid, day, slot["id"], status),
                        )
            st.success(f"Availability saved for {professor['name']}.")


def admin_generate():
    st.subheader("⚙️ Generate & Publish Timetable")

    semester = int(get_setting("current_semester", 1))
    courses = query("SELECT * FROM courses WHERE semester = %s", (semester,))
    rooms = query("SELECT capacity, is_lab FROM rooms")
    total_groups = sum(T.group_plan(c, rooms)[0] for c in courses) if rooms else 0
    cohorts = sorted({(c["year"], c["major"]) for c in courses})

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Semester", semester)
    col2.metric("Courses", len(courses))
    col3.metric("Course groups", total_groups)
    col4.metric("Rooms", len(rooms))

    st.caption(
        "The timetable is built BEFORE students register, year by year: "
        "Year 1 first, then Year 2, then Year 3. Each later year avoids the "
        "retake groups of earlier-year courses its irregular students must "
        "take, so they can register without clashes. Each course is split "
        "into groups (students ÷ max group size, set in 👥 Students & Groups)."
    )
    st.caption(
        "Year / major covered: "
        + ", ".join(f"Year {y} {T.MAJORS.get(m, m)}" for y, m in cohorts)
    )

    all_years = sorted({c["year"] for c in courses})
    chosen_years = st.multiselect(
        "Generate the timetable for",
        all_years,
        default=all_years,
        format_func=lambda y: f"Year {y}",
        help="Generate one year or several. Tip: generate in order (Year 1 → 2 → 3) "
             "so later years can avoid the retake groups of earlier years.",
    )

    base_run_id = None
    previous_runs = T.list_runs()
    if chosen_years and set(chosen_years) != set(all_years) and previous_runs:
        published = T.published_run()
        default_index = next(
            (i for i, r in enumerate(previous_runs) if r["published"]), 0
        )
        base = st.selectbox(
            "Keep the other years from",
            [None] + previous_runs,
            index=default_index + 1,
            format_func=lambda r: "Nothing (only the chosen years)" if r is None
            else f"Run #{r['run_id']} · score {r['score']}/100"
            + (" · published" if r["published"] else ""),
        )
        base_run_id = base["run_id"] if base else None
        st.caption(
            "The years you did not choose are copied unchanged from this run; "
            "the chosen years are built around them (no room or professor clash)."
        )

    if st.button("🚀 Generate Optimized Timetable", type="primary",
                 disabled=not chosen_years):
        with st.spinner("Stage 1: CP-SAT (hard rules) · Stage 2: Simulated Annealing..."):
            result = T.generate(years=chosen_years, base_run_id=base_run_id)

        if result["errors"]:
            st.error(
                f"Attempt #{result.get('run_id', '?')} failed and was saved in the "
                "history:"
            )
            for error in result["errors"]:
                st.write(f"- {error}")
        else:
            st.success(
                f"Attempt #{result['run_id']} saved · {result['sessions']} sessions · "
                f"{result['streams']} year/major groups · seed {result['seed']} "
                "(every attempt uses a new seed, so it gives a different timetable)"
            )
            if result["merged"]:
                st.info(
                    f"🏛️ {result['merged']} merged lecture(s) in big halls for "
                    f"doctors with limited availability: {', '.join(result['limited'])}"
                )
            col1, col2, col3 = st.columns(3)
            col1.metric(
                "Stage 1 · CP-SAT (valid)",
                f"{result['score_before']}/100",
                help=f"Penalty {result['penalty_before']} · "
                     f"{result['cpsat_time']:.1f} s · {result['status']}",
            )
            col2.metric(
                "Stage 2 · Simulated Annealing",
                f"{result['score']}/100",
                delta=result["score"] - result["score_before"],
                help=f"Penalty {result['penalty_after']} · {result['sa_time']:.1f} s",
            )
            col3.metric(
                "Penalty",
                result["penalty_after"],
                delta=result["penalty_after"] - result["penalty_before"],
                delta_color="inverse",
            )
            st.caption(
                f"Not preferred: {result['not_preferred']} · "
                f"single-class days: {result['single_class_days']} · "
                "Score = 100 − 5 × not preferred − 10 × single-class days"
            )
            st.markdown("**Generated year by year** (earlier years fixed first):")
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Year": y["year"],
                            "Sessions": y["sessions"],
                            "Retake courses protected": y["retakes"],
                            "Retake protection": y["protection"],
                            "Penalty CP-SAT → SA": f"{y['penalty_before']} → {y['penalty_after']}",
                        }
                        for y in result["years"]
                    ]
                ),
                hide_index=True,
                width="stretch",
            )

    history = T.list_runs(include_failed=True)
    runs = [r for r in history if r["outcome"] == "success"]
    if not history:
        st.info("No timetable generated yet.")
        return

    st.markdown("---")
    st.subheader("📜 All generation attempts")
    final = next((r for r in runs if r["published"]), None)
    col1, col2, col3 = st.columns(3)
    col1.metric("Attempts", len(history))
    col2.metric("Successful", len(runs))
    col3.metric("Failed", len(history) - len(runs))
    if final:
        st.success(
            f"⭐ Final version: attempt #{final['run_id']} · score {final['score']}/100 "
            "(published, used by students)"
        )
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Attempt": r["run_id"],
                    "Created": r["created_at"].strftime("%Y-%m-%d %H:%M"),
                    "Years": r.get("years") or "all",
                    "Result": "✅ Success" if r["outcome"] == "success" else "❌ Failed",
                    "Score": f"{r['score']}/100" if r["outcome"] == "success" else "-",
                    "Penalty CP-SAT → SA": (
                        f"{r['penalty_cpsat']} → {r['penalty_final']}"
                        if r["outcome"] == "success" else "-"
                    ),
                    "Not preferred": r["not_preferred"] if r["outcome"] == "success" else "-",
                    "Single-class days": (
                        r["single_class_days"] if r["outcome"] == "success" else "-"
                    ),
                    "Reason": r.get("message") or "",
                    "Final": "⭐ published" if r["published"] else "",
                }
                for r in history
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    if not runs:
        st.info("No successful attempt yet: fix the reasons above and generate again.")
        return
    st.caption("Open any successful attempt in 📅 View Timetable to compare it.")

    col1, col2 = st.columns([3, 1])
    run = col1.selectbox(
        "Run",
        runs,
        format_func=lambda r: f"Run #{r['run_id']} · score {r['score']}/100",
        label_visibility="collapsed",
        key="publish_run",
    )
    if col2.button("📢 Publish as final version"):
        T.publish(run["run_id"])
        st.session_state.published_message = (
            f"Run #{run['run_id']} published. Students can now register."
        )
        st.rerun()

    if "published_message" in st.session_state:
        st.success(st.session_state.pop("published_message"))

    registered = query("SELECT COUNT(*) AS n FROM enrollments")[0]["n"]
    if registered:
        st.caption(
            f"⚠️ {registered} registrations exist. Publishing a different run "
            "changes the times of their groups."
        )


def admin_view_timetable():
    st.subheader("📅 View Timetable")

    runs = T.list_runs()
    if not runs:
        st.info("No timetable generated yet.")
        return

    published_index = next(
        (i for i, r in enumerate(runs) if r["published"]), 0
    )
    run = st.selectbox(
        "Run",
        runs,
        index=published_index,
        format_func=lambda r: (
            f"Run #{r['run_id']} · score {r['score']}/100"
            + (" · published" if r["published"] else "")
        ),
        key="view_run",
    )
    entries = T.run_entries(run["run_id"])

    view = st.radio(
        "Show timetable for",
        ["Year & major", "Course group", "Professor", "Room"],
        horizontal=True,
    )

    if view == "Year & major":
        cohorts = sorted({(e["year"], e["major"]) for e in entries})
        years_with_tracks = {y for y, m in cohorts if m != "ALL"}
        cohorts = [(y, m) for y, m in cohorts if not (m == "ALL" and y in years_with_tracks)]
        col1, col2 = st.columns(2)
        year, major = col1.selectbox(
            "Year & major",
            cohorts,
            format_func=lambda c: f"Year {c[0]} · {T.MAJORS.get(c[1], c[1])}",
        )
        groups = max(
            (e["group_no"] for e in entries
             if e["year"] == year and e["major"] in (major, "ALL")),
            default=1,
        )
        k = col2.selectbox("Group", list(range(1, groups + 1)),
                           format_func=lambda g: f"Group {g}")
        shown = T.stream_entries(entries, year, major, k)
        title = f"Year {year} · {T.MAJORS.get(major, major)} · Group {k}"
        st.caption(
            f"Year {year} {T.MAJORS.get(major, major)} students in Group {k} of "
            "each course get this clash-free week."
        )
    elif view == "Course group":
        names = sorted({f"{e['course_code']} G{e['group_no']}" for e in entries})
        chosen = st.selectbox("Course group", names)
        shown = [e for e in entries if f"{e['course_code']} G{e['group_no']}" == chosen]
        title = chosen
    elif view == "Professor":
        chosen = st.selectbox("Professor", sorted({e["professor"] for e in entries}))
        shown = [e for e in entries if e["professor"] == chosen]
        title = chosen
    else:
        chosen = st.selectbox("Room", sorted({e["room_name"] for e in entries}))
        shown = [e for e in entries if e["room_name"] == chosen]
        title = chosen

    subtitle = (
        f"Semester {run['semester']} · Run #{run['run_id']} · "
        f"score {run['score']}/100"
        + (" · published" if run["published"] else "")
    )
    st.html(T.week_html(shown, title, subtitle))
    st.download_button(
        "🖨️ Download timetable (open and print)",
        T.week_html_page(shown, title, subtitle),
        file_name=f"timetable_{title.replace(' ', '_').replace('·', '')}.html",
        mime="text/html",
    )


def admin_students_groups():
    st.subheader("👥 Students & Groups")
    st.caption(
        "Enter how many students are in each year (Year 3 per major) and the "
        "maximum students allowed in one group. Groups per course = students ÷ "
        "max group size (rounded up). Rooms are then chosen automatically so "
        "every group fits."
    )
    counts = T.student_counts()

    col1, col2 = st.columns(2)
    y1 = col1.number_input("Year 1 students", min_value=0, step=1,
                           value=counts.get("students_y1", 0))
    y2 = col2.number_input("Year 2 students", min_value=0, step=1,
                           value=counts.get("students_y2", 0))
    st.markdown("**Year 3 (majors start in Year 3)**")
    col1, col2, col3 = st.columns(3)
    y3 = {}
    for col, major in zip((col1, col2, col3), ("AI", "FIN", "MED")):
        y3[major] = col.number_input(
            f"Year 3 · {T.MAJORS[major]} students", min_value=0, step=1,
            value=counts.get(f"students_y3_{major}", 0),
        )
    st.caption(f"Year 3 total: {sum(y3.values())} students")
    max_group = st.number_input("Maximum students per group", min_value=1, step=1,
                                value=counts.get("max_group_size", 45))

    if st.button("💾 Save students & groups", type="primary"):
        set_setting("students_y1", int(y1))
        set_setting("students_y2", int(y2))
        for major, n in y3.items():
            set_setting(f"students_y3_{major}", int(n))
        set_setting("max_group_size", int(max_group))
        st.success("Saved. Generate the timetable again to use the new groups.")
        st.rerun()

    # preview: groups per course with these numbers
    semester = int(get_setting("current_semester", 1))
    rooms = query("SELECT capacity, is_lab FROM rooms")
    courses = query(
        "SELECT * FROM courses WHERE semester = %s ORDER BY year, major, course_code",
        (semester,),
    )
    if courses and rooms:
        rows = []
        for c in courses:
            n_groups, seats = T.group_plan(c, rooms, counts)
            fitting = [r["capacity"] for r in rooms if r["is_lab"] or not c["requires_lab"]]
            rows.append({
                "Code": c["course_code"],
                "Year": c["year"],
                "Major": T.MAJORS.get(c["major"], c["major"]),
                "Students": T.course_students(c, counts),
                "Groups": n_groups,
                "Students per group": seats,
                "Room type": "Lab" if c["requires_lab"] else "Hall",
                "Rooms that fit a group": sum(1 for cap in fitting if cap >= seats),
            })
        st.markdown(f"**Preview · semester {semester}**")
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def admin_schedule():
    st.header("🗓️ Schedule Management")
    tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs(
        [
            "👨‍🏫 Professors",
            "🕐 Availability",
            "👥 Students & Groups",
            "🏫 Rooms",
            "⚙️ Generate & Publish",
            "📅 View Timetable",
        ]
    )
    with tab1:
        admin_professors()
    with tab2:
        admin_availability()
    with tab3:
        admin_students_groups()
    with tab4:
        admin_rooms()
    with tab5:
        admin_generate()
    with tab6:
        admin_view_timetable()


# =========================================================
# EXAM TIMETABLE (admin)
# =========================================================

def exam_settings_tab():
    st.subheader("⚙️ Exam period settings")
    s = X.exam_settings()
    col1, col2 = st.columns(2)
    start = col1.date_input("First exam day", value=s["start"])
    days = col2.number_input("Number of exam days (Fridays are skipped)",
                             min_value=1, value=s["days"], step=1)
    slots = st.text_input(
        "Exam slots per day (comma separated)",
        value=", ".join(s["slots"]),
        help="Example: 09:00-11:00, 12:00-14:00, 15:00-17:00",
    )
    per_proctor = st.number_input(
        "Students per proctor (each exam room needs at least 1)",
        min_value=1, value=s["per_proctor"], step=1,
    )
    if st.button("💾 Save exam settings", type="primary"):
        clean = ",".join(x.strip() for x in slots.split(",") if x.strip())
        if not clean:
            st.error("Add at least one exam slot.")
        else:
            set_setting("exam_start_date", start.isoformat())
            set_setting("exam_days", int(days))
            set_setting("exam_slots", clean)
            set_setting("students_per_proctor", int(per_proctor))
            st.success("Exam settings saved.")


def exam_proctors_tab():
    st.subheader("👥 Proctors")
    with st.form("add_proctor", clear_on_submit=True):
        name = st.text_input("Proctor name", placeholder="Example: TA Ahmed")
        if st.form_submit_button("➕ Add proctor", type="primary"):
            if not name.strip():
                st.error("Enter a name.")
            elif query("SELECT 1 FROM proctors WHERE LOWER(name) = LOWER(%s)",
                       (name.strip(),)):
                st.warning("This proctor already exists.")
            else:
                execute("INSERT INTO proctors (name) VALUES (%s)", (name.strip(),))
                st.rerun()

    if st.button("👨‍🏫 Add all professors as proctors"):
        execute(
            "INSERT INTO proctors (name) SELECT name FROM professors "
            "ON CONFLICT (name) DO NOTHING"
        )
        st.rerun()

    proctors = query("SELECT * FROM proctors ORDER BY name")
    st.caption(f"{len(proctors)} proctor(s)")
    for p in proctors:
        col1, col2 = st.columns([5, 1])
        col1.write(p["name"])
        if col2.button("Delete", key=f"del_proctor_{p['proctor_id']}"):
            execute("DELETE FROM proctors WHERE proctor_id = %s", (p["proctor_id"],))
            st.rerun()


def exam_generate_tab():
    st.subheader("🚀 Generate exam timetable")
    s = X.exam_settings()
    semester = get_setting("current_semester", "1")
    courses = query("SELECT COUNT(*) AS n FROM courses WHERE semester = %s",
                    (int(semester),))[0]["n"]
    proctor_count = query("SELECT COUNT(*) AS n FROM proctors")[0]["n"]
    periods = len(X.exam_dates(s["start"], s["days"])) * len(s["slots"])

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Semester", semester)
    col2.metric("Exams (courses)", courses)
    col3.metric("Exam periods", periods)
    col4.metric("Proctors", proctor_count)
    st.caption(
        "All 3 years are scheduled together: courses of the same year and "
        "major, and any two courses the same student registered (irregular "
        "students across years), never have exams at the same time. Then "
        "proctors are shared so everyone supervises the same number of exams."
    )

    if st.button("🚀 Generate Exam Timetable", type="primary"):
        with st.spinner("Step 1: scheduling exams · Step 2: assigning proctors fairly..."):
            result = X.generate_exams()
        if result["errors"]:
            st.error("The exam timetable could not be generated:")
            for e in result["errors"]:
                st.write(f"- {e}")
        else:
            e, p = result["exam_info"], result["proctor_info"]
            st.success(
                f"{result['exams']} exams in {result['rooms_used']} exam rooms · "
                f"0 student clashes · solved in {e['seconds'] + p['seconds']:.1f} s"
            )
            col1, col2, col3 = st.columns(3)
            col1.metric("Same-day exams (year/major)", e["same_day"])
            col2.metric(
                "Sessions per proctor",
                str(p["low"]) if p["low"] == p["high"] else f"{p['low']}–{p['high']}",
            )
            col3.metric("Proctor double days", p["doubles"])

    rows = X.exam_rows()
    if rows:
        st.markdown("---")
        st.subheader("📅 Exam timetable")
        st.dataframe(
            pd.DataFrame(
                [{
                    "Date": r["exam_date"].strftime("%a %d %b %Y"),
                    "Time": r["time"],
                    "Code": r["course_code"],
                    "Course": r["course_name"],
                    "Year": r["year"],
                    "Room": r["room_name"],
                    "Students": r["students"],
                    "Proctors": r["proctors"],
                } for r in rows]
            ),
            hide_index=True,
            width="stretch",
        )
        st.caption("Filter by year, proctor or room in the 📅 View tab.")

    loads = X.proctor_loads()
    if loads and any(l["sessions"] for l in loads):
        st.markdown("---")
        st.subheader("⚖️ Fairness check")
        st.dataframe(
            pd.DataFrame(
                [{"Proctor": l["name"], "Exam sessions": l["sessions"],
                  "Exam days": l["days"]} for l in loads]
            ),
            hide_index=True,
            width="stretch",
        )
        values = [l["sessions"] for l in loads]
        st.caption(
            f"Min {min(values)} · max {max(values)} sessions per proctor "
            f"(difference {max(values) - min(values)})."
        )


def exam_view_tab():
    st.subheader("📅 Exam timetable")
    rows = X.exam_rows()
    if not rows:
        st.info("No exam timetable generated yet.")
        return

    view = st.radio("Show", ["All exams", "Year & major", "Proctor", "Room"],
                    horizontal=True, key="exam_view")
    shown = rows
    if view == "Year & major":
        cohorts = sorted({(r["year"], r["major"]) for r in rows})
        tracks = {y for y, m in cohorts if m != "ALL"}
        cohorts = [(y, m) for y, m in cohorts if not (m == "ALL" and y in tracks)]
        year, major = st.selectbox(
            "Year & major", cohorts,
            format_func=lambda c: f"Year {c[0]} · {T.MAJORS.get(c[1], c[1])}",
            key="exam_cohort",
        )
        shown = [r for r in rows if r["year"] == year and r["major"] in (major, "ALL")]
    elif view == "Proctor":
        names = sorted({n.strip() for r in rows for n in r["proctors"].split(",") if n.strip()})
        name = st.selectbox("Proctor", names, key="exam_proctor")
        shown = [r for r in rows if name in [n.strip() for n in r["proctors"].split(",")]]
    elif view == "Room":
        room = st.selectbox("Room", sorted({r["room_name"] for r in rows}), key="exam_room")
        shown = [r for r in rows if r["room_name"] == room]

    st.dataframe(
        pd.DataFrame(
            [{
                "Date": r["exam_date"].strftime("%a %d %b %Y"),
                "Time": r["time"],
                "Code": r["course_code"],
                "Course": r["course_name"],
                "Year": r["year"],
                "Major": T.MAJORS.get(r["major"], r["major"]),
                "Room": r["room_name"],
                "Students": r["students"],
                "Proctors": r["proctors"],
            } for r in shown]
        ),
        hide_index=True,
        width="stretch",
    )


def admin_exams():
    X.ensure_tables()
    st.header("📝 Exam Timetable")
    tab1, tab2, tab3, tab4 = st.tabs(
        ["🚀 Generate", "📅 View", "👥 Proctors", "⚙️ Settings"]
    )
    with tab1:
        exam_generate_tab()
    with tab2:
        exam_view_tab()
    with tab3:
        exam_proctors_tab()
    with tab4:
        exam_settings_tab()


def admin_settings(user):
    st.header("⚙️ Settings")
    col1, col2 = st.columns(2)
    semester = col1.selectbox(
        "Current semester",
        [1, 2],
        index=int(get_setting("current_semester", 1)) - 1,
    )
    max_credits = col2.number_input(
        "Default max credit hours per student",
        1, 30, int(get_setting("max_credits", 21)),
    )
    if st.button("💾 Save settings", type="primary"):
        set_setting("current_semester", semester)
        set_setting("max_credits", int(max_credits))
        st.success("Settings saved.")

    st.markdown("---")
    st.subheader("Change admin password")
    new_password = st.text_input("New password", type="password")
    if st.button("Save password"):
        if len(new_password) < 6:
            st.error("At least 6 characters.")
        else:
            execute(
                "UPDATE admins SET password_hash = %s WHERE admin_id = %s",
                (hash_password(new_password), user["id"]),
            )
            st.success("Password changed.")


def admin_page(user):
    st.sidebar.write(f"🛠️ Admin: **{user['name']}**")
    page = st.sidebar.radio(
        "Menu",
        [
            "Schedule Management",
            "Exam Timetable",
            "Students",
            "Courses & Prerequisites",
            "Results",
            "Register Student",
            "Irregular Plans",
            "Settings",
        ],
    )
    if st.sidebar.button("Log out"):
        logout()

    if page == "Schedule Management":
        admin_schedule()
    elif page == "Exam Timetable":
        admin_exams()
    elif page == "Students":
        admin_students()
    elif page == "Courses & Prerequisites":
        admin_courses()
    elif page == "Results":
        admin_results()
    elif page == "Register Student":
        admin_register()
    elif page == "Irregular Plans":
        admin_irregular()
    else:
        admin_settings(user)


# =========================================================
# MAIN
# =========================================================

user = st.session_state.user

try:
    if user is None:
        login_page()
    elif user["role"] == "admin":
        admin_page(user)
    else:
        student_page(user)
except Exception as error:
    st.error(f"Database error: {error}")
    st.caption("Check your .env file and that setup_database.py has been run.")

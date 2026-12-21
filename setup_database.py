"""Creates the portal tables and loads sample data.

Run it ONCE with the Run button in VS Code.
WARNING: it deletes the old tables from setup_real_db.py
(students, courses, enrollments, rooms, professors, timetable)
and rebuilds them in the new format.
"""
from db import get_connection, hash_password

SCHEMA = """
DROP TABLE IF EXISTS exam_proctors, exam_schedule, proctors,
    timetable_entries, timetable_runs,
    professor_availability, timetable, enrollments, results,
    prerequisites, courses, rooms, professors, students,
    student_groups, admins, settings CASCADE;

CREATE TABLE admins (
    admin_id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE NOT NULL,
    password_hash VARCHAR(64) NOT NULL
);

CREATE TABLE students (
    student_id BIGINT PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    year INT NOT NULL CHECK (year BETWEEN 1 AND 4),
    password_hash VARCHAR(64) NOT NULL,
    major VARCHAR(10) NOT NULL DEFAULT 'ALL'   -- ALL = no major yet (Years 1-2)
);

CREATE TABLE professors (
    professor_id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL
);

CREATE TABLE rooms (
    room_id SERIAL PRIMARY KEY,
    room_name VARCHAR(50) UNIQUE NOT NULL,
    capacity INT NOT NULL CHECK (capacity > 0),
    is_lab BOOLEAN DEFAULT FALSE
);

CREATE TABLE courses (
    course_id SERIAL PRIMARY KEY,
    course_code VARCHAR(20) UNIQUE NOT NULL,
    course_name VARCHAR(100) NOT NULL,
    year INT NOT NULL CHECK (year BETWEEN 1 AND 4),
    semester INT NOT NULL CHECK (semester IN (1, 2)),
    credit_hours INT NOT NULL DEFAULT 3,
    capacity INT NOT NULL DEFAULT 45,      -- max students in the course
    major VARCHAR(10) NOT NULL DEFAULT 'ALL',  -- ALL = common to every major
    requires_lab BOOLEAN DEFAULT FALSE,     -- tutorials go to a lab
    lecture_sessions INT NOT NULL DEFAULT 1,  -- 90-min lectures per week
    tutorial_sessions INT NOT NULL DEFAULT 1, -- 90-min tutorials per week
    tutorials_by_professor BOOLEAN NOT NULL DEFAULT FALSE, -- FALSE = a TA teaches them
    professor_id INT REFERENCES professors(professor_id) ON DELETE SET NULL
);

-- course_id needs prerequisite_id to be PASSED first
CREATE TABLE prerequisites (
    course_id INT REFERENCES courses(course_id) ON DELETE CASCADE,
    prerequisite_id INT REFERENCES courses(course_id) ON DELETE CASCADE,
    PRIMARY KEY (course_id, prerequisite_id),
    CHECK (course_id <> prerequisite_id)
);

-- the transcript: one row per student per course already taken
CREATE TABLE results (
    student_id BIGINT REFERENCES students(student_id) ON DELETE CASCADE,
    course_id INT REFERENCES courses(course_id) ON DELETE CASCADE,
    status VARCHAR(10) NOT NULL CHECK (status IN ('Passed', 'Failed')),
    PRIMARY KEY (student_id, course_id)
);

-- current semester registration, with the group the student chose
CREATE TABLE enrollments (
    student_id BIGINT REFERENCES students(student_id) ON DELETE CASCADE,
    course_id INT REFERENCES courses(course_id) ON DELETE CASCADE,
    group_no INT NOT NULL CHECK (group_no >= 1),
    registered_by VARCHAR(10) NOT NULL DEFAULT 'student',
    PRIMARY KEY (student_id, course_id)
);

-- only the special periods are stored; anything not listed = available
CREATE TABLE professor_availability (
    professor_id INT REFERENCES professors(professor_id) ON DELETE CASCADE,
    day VARCHAR(10) NOT NULL,
    slot_id INT NOT NULL CHECK (slot_id BETWEEN 1 AND 6),
    status VARCHAR(12) NOT NULL CHECK (status IN ('unavailable', 'preferred')),
    PRIMARY KEY (professor_id, day, slot_id)
);

-- every press of "Generate" is saved as a run; one run is published
CREATE TABLE timetable_runs (
    run_id SERIAL PRIMARY KEY,
    created_at TIMESTAMP DEFAULT NOW(),
    semester INT NOT NULL,
    status VARCHAR(20) NOT NULL,
    score INT NOT NULL,
    penalty_cpsat INT NOT NULL,           -- before simulated annealing
    penalty_final INT NOT NULL,           -- after simulated annealing
    not_preferred INT NOT NULL,
    single_class_days INT NOT NULL,
    solve_seconds NUMERIC(8, 2) NOT NULL,
    published BOOLEAN DEFAULT FALSE,
    outcome VARCHAR(10) NOT NULL DEFAULT 'success',  -- success / failed
    message TEXT,                         -- why an attempt failed
    years VARCHAR(20),                    -- years generated, e.g. 1,2,3
    seed INT                              -- random seed: new every attempt
);

CREATE TABLE timetable_entries (
    entry_id SERIAL PRIMARY KEY,
    run_id INT REFERENCES timetable_runs(run_id) ON DELETE CASCADE,
    course_id INT REFERENCES courses(course_id) ON DELETE CASCADE,
    group_no INT NOT NULL,
    session_type VARCHAR(10) NOT NULL,
    day VARCHAR(10) NOT NULL,
    slot_id INT NOT NULL,
    room_id INT REFERENCES rooms(room_id) ON DELETE CASCADE,
    professor_id INT REFERENCES professors(professor_id) ON DELETE CASCADE,
    merged BOOLEAN NOT NULL DEFAULT FALSE -- several groups in one big hall
);

CREATE TABLE settings (
    key VARCHAR(50) PRIMARY KEY,
    value VARCHAR(100) NOT NULL
);
"""


def seed(cur):
    # ---------- admin (change the password after the first login) ----------
    cur.execute(
        "INSERT INTO admins (username, password_hash) VALUES (%s, %s)",
        ("admin", hash_password("admin123")),
    )

    # ---------- settings ----------
    cur.execute(
        "INSERT INTO settings (key, value) VALUES "
        "('current_semester', '1'), ('max_credits', '21'), "
        "('students_y1', '90'), ('students_y2', '90'), ('students_y3_AI', '45'), "
        "('students_y3_FIN', '45'), ('students_y3_MED', '45'), ('max_group_size', '45')"
    )

    # ---------- professors ----------
    for name in [
        "Dr. Hesham Mansour", "Dr. Mohamed Tharwat", "Dr. Walaa Hassan",
        "Dr. Raghda Essam", "Dr. Hazem Hussein", "Dr. Hoda",
    ]:
        cur.execute("INSERT INTO professors (name) VALUES (%s)", (name,))

    # ---------- exam proctors: professors + sample teaching assistants ----------
    cur.execute(
        "CREATE TABLE proctors (proctor_id SERIAL PRIMARY KEY, "
        "name VARCHAR(100) UNIQUE NOT NULL)"
    )
    cur.execute("INSERT INTO proctors (name) SELECT name FROM professors")
    for name in ["TA Ahmed", "TA Mona", "TA Karim", "TA Salma"]:
        cur.execute("INSERT INTO proctors (name) VALUES (%s)", (name,))

    # ---------- sample availability (edit in Schedule Management) ----------
    # Dr. Hesham Mansour: cannot teach Monday mornings, prefers 09:00-15:00
    for slot in (1, 2):
        cur.execute(
            "INSERT INTO professor_availability VALUES (1, 'Monday', %s, 'unavailable')",
            (slot,),
        )
    for day in ("Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"):
        for slot in ((3, 4) if day == "Monday" else (1, 2, 3, 4)):
            cur.execute(
                "INSERT INTO professor_availability VALUES (1, %s, %s, 'preferred')",
                (day, slot),
            )

    # ---------- rooms ----------
    for name, cap, lab in [
        ("Hall G1", 45, False), ("Hall G2", 45, False), ("Hall G3", 45, False),
        ("Lab A", 45, True), ("Lab B", 45, True),
    ]:
        cur.execute(
            "INSERT INTO rooms (room_name, capacity, is_lab) VALUES (%s, %s, %s)",
            (name, cap, lab),
        )

    # ---------- courses ----------
    # (code, name, year, semester, credits, capacity, lab, professor, major)
    # capacity / room size = number of groups (e.g. 90 / 45 = 2 groups)
    # major: ALL = common course, AI / FIN / MED = Year 3 tracks
    # Each course: 1 lecture (by the professor) + 1 tutorial (by a TA) per week
    courses = [
        # Year 1 - common (SAMPLE: replace with the real Year 1 plan)
        ("CS101", "Introduction to Programming", 1, 1, 3, 90, True, 3, "ALL"),
        ("MTH101", "Calculus I", 1, 1, 3, 90, False, 1, "ALL"),
        ("BUS101", "Introduction to Business", 1, 1, 3, 90, False, 4, "ALL"),
        ("CS102", "Computer Fundamentals", 1, 1, 3, 90, True, 2, "ALL"),
        ("ENG101", "English 1", 1, 1, 2, 90, False, 5, "ALL"),
        ("FRE101", "French 1", 1, 1, 2, 90, False, 6, "ALL"),
        ("CS103", "Object-Oriented Programming", 1, 2, 3, 90, True, 3, "ALL"),
        ("MTH102", "Linear Algebra", 1, 2, 3, 90, False, 1, "ALL"),
        ("ENG102", "English 2", 1, 2, 2, 90, False, 5, "ALL"),
        ("FRE102", "French 2", 1, 2, 2, 90, False, 6, "ALL"),
        # Year 2 - common (MTH205 -> AML206 is the prerequisite example)
        ("MTH205", "Mathematics for Machine Learning", 2, 1, 3, 90, False, 1, "ALL"),
        ("AML206", "Applied Machine Learning", 2, 2, 3, 90, True, 1, "ALL"),
        ("MGT406", "Agile, Scrum & DevOps", 2, 1, 3, 90, False, 1, "ALL"),
        ("DAT404", "Big Data Analysis", 2, 1, 3, 90, True, 4, "ALL"),
        ("ENG201", "Year 2 English", 2, 1, 2, 90, False, 5, "ALL"),
        ("MGT305", "Supply Chain Management", 2, 1, 3, 90, False, 1, "ALL"),
        ("FRE201", "French 3", 2, 1, 2, 90, False, 6, "ALL"),
        ("VR402", "Augmented & Virtual Reality", 2, 1, 3, 90, True, 2, "ALL"),
        # Year 3 - common to all tracks
        ("PRJ301", "Graduation Project", 3, 1, 2, 135, False, 3, "ALL"),
        ("DAT301", "Data Wrangling & Visualization", 3, 1, 3, 135, True, 4, "ALL"),
        ("ENG301", "English Int. Career Prep", 3, 1, 2, 135, False, 5, "ALL"),
        ("FRE301", "French 5", 3, 1, 2, 135, False, 6, "ALL"),
        # Year 3 - AI track
        ("AI301", "Unsupervised Machine Learning", 3, 1, 3, 45, True, 1, "AI"),
        ("AI302", "Statistical ML & Inference", 3, 1, 3, 45, True, 1, "AI"),
        ("AI303", "Deep Neural Networks", 3, 1, 3, 45, True, 2, "AI"),
        ("AI304", "NLP & Transformers", 3, 1, 3, 45, True, 2, "AI"),
        # Year 3 - FinTech track
        ("FIN301", "Cloud Computing Strategies in FinTech", 3, 1, 3, 45, True, 1, "FIN"),
        ("FIN302", "Blockchain Technology", 3, 1, 3, 45, True, 1, "FIN"),
        ("FIN303", "E-Business & Payment Systems", 3, 1, 3, 45, False, 2, "FIN"),
        ("FIN304", "AI Applications in Financial Services", 3, 1, 3, 45, True, 2, "FIN"),
        # Year 3 - Media track
        ("MED301", "Digital Media and Interactive Systems", 3, 1, 3, 45, True, 1, "MED"),
        ("MED302", "Advanced Full-Stack Web Development", 3, 1, 3, 45, True, 1, "MED"),
        ("MED303", "Human Computer Interaction", 3, 1, 3, 45, False, 2, "MED"),
        ("MED304", "Game Design and Development", 3, 1, 3, 45, True, 2, "MED"),
    ]
    for row in courses:
        cur.execute(
            "INSERT INTO courses (course_code, course_name, year, semester, "
            "credit_hours, capacity, requires_lab, professor_id, major) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            row,
        )

    # ---------- prerequisites: (course, needs) ----------
    for course, needs in [
        ("CS103", "CS101"),
        ("MTH102", "MTH101"),
        ("ENG102", "ENG101"),
        ("FRE102", "FRE101"),
        ("MTH205", "MTH101"),
        ("ENG201", "ENG102"),
        ("FRE201", "FRE102"),
        ("AML206", "MTH205"),
        ("AI301", "MTH205"),
        ("ENG301", "ENG201"),
        ("FRE301", "FRE201"),
    ]:
        cur.execute(
            "INSERT INTO prerequisites "
            "SELECT c.course_id, p.course_id FROM courses c, courses p "
            "WHERE c.course_code = %s AND p.course_code = %s",
            (course, needs),
        )

    # ---------- students (default password = student ID) ----------
    # (id, name, year, major, failed courses, courses never taken)
    students = [
        # Year 1 - first semester, nothing taken yet
        (242600001, "Sara Ahmed", 1, "ALL", [], []),
        (242600002, "Omar Khaled", 1, "ALL", [], []),
        # Year 2
        (242500101, "Nada Hassan", 2, "ALL", [], []),
        (242500102, "Youssef Adel", 2, "ALL", ["MTH101", "CS101"], ["MTH102", "CS103"]),
        # Year 3 (team)
        (242500079, "Rodaina El Goussi", 3, "AI", [], []),
        (242500080, "Mariam Mohammed Akmal", 3, "AI", [], []),
        (242500324, "Eyad Abdullah", 3, "AI", ["MGT406", "DAT404", "ENG201"], []),
        (242500999, "Mahmoud Hesham Gharib", 3, "AI",
         ["MGT406", "ENG201", "MGT305", "FRE201", "VR402", "MTH205"], ["AML206"]),
    ]
    for sid, name, year, major, failed, not_taken in students:
        cur.execute(
            "INSERT INTO students (student_id, name, year, major, password_hash) "
            "VALUES (%s, %s, %s, %s, %s)",
            (sid, name, year, major, hash_password(sid)),
        )
        # results for every course of the years already finished
        cur.execute(
            "INSERT INTO results (student_id, course_id, status) "
            "SELECT %s, course_id, CASE WHEN course_code = ANY(%s) "
            "THEN 'Failed' ELSE 'Passed' END FROM courses "
            "WHERE year < %s AND NOT (course_code = ANY(%s))",
            (sid, failed, year, not_taken),
        )


def main():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(SCHEMA)
    seed(cur)
    conn.commit()
    cur.close()
    conn.close()
    print("Database ready.")
    print("Admin login:   admin / admin123")
    print("Student login: student ID / student ID (e.g. 242500079 / 242500079)")


if __name__ == "__main__":
    main()

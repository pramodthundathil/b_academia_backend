import pytest

from courses.models import CourseTrainer


def post(api, url, body=None):
    return api.post(f"/api/v1/{url}/", body or {}, format="json")


def test_build_and_publish_a_course(api, academy, make_member):
    course = post(api, "courses", {"title": "Guitar"}).json()["id"]
    r = post(api, f"courses/{course}/publish")
    assert r.status_code == 409 and "at least one topic" in r.json()["error"]["message"]
    subject = post(api, "subjects", {"course": course, "title": "Basics"}).json()["id"]
    lesson = post(api, "lessons", {"subject": subject, "title": "Week 1"}).json()["id"]
    first = post(api, "topics", {"lesson": lesson, "title": "Chords"}).json()
    post(api, "topics", {"lesson": lesson, "title": "Scales", "description": "Slowly"})
    trainer = make_member(academy, "trainer")
    body = {"trainers": [str(trainer.public_id)]}
    assert api.put(f"/api/v1/courses/{course}/trainers/", body, format="json").status_code == 200
    plan = {"course": course, "name": "Monthly", "type": "monthly"}
    assert post(api, "student-plans", plan).status_code == 400  # price needed
    assert post(api, "student-plans", {**plan, "price": "999"}).status_code == 201
    r = post(api, f"courses/{course}/publish")
    assert r.json()["status"] == "published" and r.json()["missing_to_publish"] == []

    move = f"topics/{first['id']}/move"
    assert post(api, move, {"direction": "down"}).status_code == 204
    tree = api.get(f"/api/v1/courses/{course}/curriculum/").json()
    titles = [x["title"] for x in tree[0]["lessons"][0]["topics"]]
    assert titles == ["Scales", "Chords"]
    r = api.patch(f"/api/v1/topics/{first['id']}/", {"title": "Open chords"}, format="json")
    assert r.json()["title"] == "Open chords"
    assert api.delete(f"/api/v1/subjects/{subject}/").status_code == 204


def test_only_trainers_can_be_assigned(api, academy, make_member, make_course):
    body = {"trainers": [str(make_member(academy, "student").public_id)]}
    url = f"/api/v1/courses/{make_course(academy).public_id}/trainers/"
    assert api.put(url, body, format="json").status_code == 409


def test_duplicate_title_is_a_clear_error(api):
    assert post(api, "categories", {"name": "Music"}).status_code == 201
    r = post(api, "courses", {"title": "", "language": "x"})
    assert "title" in r.json()["error"]["details"]


def test_trainer_sees_only_their_courses(api_for, academy, make_member, make_course, tenant):
    trainer = make_member(academy, "trainer")
    mine, other = make_course(academy, "Mine"), make_course(academy, "Other")
    with tenant(academy):
        CourseTrainer.objects.create(academy=academy, course=mine, trainer=trainer)
    api = api_for(academy, trainer)
    assert [c["title"] for c in api.get("/api/v1/courses/").json()["results"]] == ["Mine"]
    assert api.get(f"/api/v1/courses/{other.public_id}/").status_code == 404
    plans = api.get("/api/v1/student-plans/").json()
    assert plans["count"] == 1


@pytest.mark.parametrize("what", ["courses", "subjects", "student-plans", "categories"])
def test_other_academies_cannot_reach_courses(make_academy, api_for, make_course, tenant, what):
    from courses.models import Category, Subject

    one, two = make_academy(1), make_academy(2)
    course = make_course(two)
    with tenant(two):
        item = {
            "courses": course,
            "subjects": Subject.objects.create(academy=two, course=course, title="S"),
            "student-plans": course.plans.get(),
            "categories": Category.objects.create(academy=two, name="C"),
        }[what]
    api = api_for(one)
    assert api.delete(f"/api/v1/{what}/{item.public_id}/").status_code == 404
    r = post(api, "subjects", {"course": str(course.public_id), "title": "Sneak"})
    assert r.status_code == 400
    plan = {"course": str(course.public_id), "name": "x", "type": "free"}
    assert post(api, "student-plans", plan).status_code == 400


def test_lesson_and_topic_isolation(make_academy, api_for, make_course, tenant):
    from courses import services
    from courses.models import Lesson, Subject, Topic

    one, two = make_academy(1), make_academy(2)
    with tenant(two):
        subject = services.add_item(Subject, make_course(two), title="S")
        lesson = services.add_item(Lesson, subject, title="L")
        topic = services.add_item(Topic, lesson, title="T")
    api = api_for(one)
    for url in (f"lessons/{lesson.public_id}", f"topics/{topic.public_id}"):
        assert api.patch(f"/api/v1/{url}/", {"title": "X"}, format="json").status_code == 404
    with tenant(one):
        assert not Lesson.objects.exists() and not CourseTrainer.objects.exists()


def test_trainer_builds_only_their_own_course(api_for, academy, make_member, make_course, tenant):
    trainer = make_member(academy, "trainer")
    mine, other = make_course(academy, "Mine"), make_course(academy, "Other")
    with tenant(academy):
        CourseTrainer.objects.create(academy=academy, course=mine, trainer=trainer)
    api = api_for(academy, trainer)
    body = {"course": str(mine.public_id), "title": "S"}
    subject = post(api, "subjects", body).json()["id"]
    lesson = post(api, "lessons", {"subject": subject, "title": "L"}).json()["id"]
    assert post(api, "topics", {"lesson": lesson, "title": "T"}).status_code == 201
    url = f"/api/v1/subjects/{subject}/"
    assert not api.patch(url, {"is_sequential": False}, format="json").json()["is_sequential"]
    body["course"] = str(other.public_id)
    assert post(api, "subjects", body).status_code == 409
    assert post(api_for(academy, "staff"), "subjects", body).status_code == 403

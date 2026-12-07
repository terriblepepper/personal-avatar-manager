"""Queries for the public Soul questionnaire and its administrative writes."""
from avatar.contracts.db import StatementSpec


_CATEGORIES = StatementSpec('soul_bank_categories', """
    SELECT c.*,count(q.id) AS total,count(q.id) FILTER (WHERE q.active) AS available
    FROM soul_question_categories c LEFT JOIN soul_questions q ON q.category_id=c.id
    GROUP BY c.id ORDER BY c.name,c.id
""")
_ACTIVE = StatementSpec('soul_bank_draw_candidates', """
    SELECT * FROM soul_questions WHERE category_id=%s AND active ORDER BY id
""")
_FILTER = """
    WHERE (%s='' OR q.category_id=%s) AND (%s::boolean IS NULL OR q.active=%s)
      AND (%s='' OR strpos(lower(q.prompt||' '||q.id),lower(%s))>0)
"""
_COUNT = StatementSpec('soul_bank_filtered_count', 'SELECT count(*) AS total FROM soul_questions q' + _FILTER)
_PAGE = StatementSpec('soul_bank_filtered_page', """
    SELECT q.*,c.name AS category_name FROM soul_questions q JOIN soul_question_categories c ON c.id=q.category_id
""" + _FILTER + ' ORDER BY q.created_at DESC,q.id LIMIT 10 OFFSET %s')
_CATEGORY = StatementSpec('soul_bank_category', 'SELECT id,name FROM soul_question_categories WHERE id=%s')
_CATEGORY_NAME_USED = StatementSpec('soul_bank_category_duplicate_name', """
    SELECT 1 FROM soul_question_categories WHERE name=%s AND id<>%s LIMIT 1
""")
_CATEGORY_COUNT = StatementSpec('soul_bank_category_count', 'SELECT count(*) AS total FROM soul_question_categories')
_CATEGORY_INSERT = """
    INSERT INTO soul_question_categories(id,name,active,created_at,updated_at)
    VALUES(%s,%s,%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
"""
_CATEGORY_NEW = StatementSpec('soul_bank_category_create', _CATEGORY_INSERT)
_CATEGORY_IMPORT = StatementSpec('soul_bank_category_import', _CATEGORY_INSERT + ' ON CONFLICT(id) DO NOTHING')
_CATEGORY_UPDATE = StatementSpec('soul_bank_category_update', """
    UPDATE soul_question_categories SET name=%s,active=%s,updated_at=CURRENT_TIMESTAMP WHERE id=%s
""")
_QUESTION = StatementSpec('soul_bank_question', 'SELECT fingerprint FROM soul_questions WHERE id=%s')
_QUESTION_HASH = StatementSpec('soul_bank_question_existing_hash', 'SELECT 1 FROM soul_questions WHERE fingerprint=%s')
_QUESTION_INSERT = StatementSpec('soul_bank_question_create', """
    INSERT INTO soul_questions(id,category_id,prompt,fingerprint,source,active,created_at,updated_at)
    VALUES(%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
""")
_QUESTION_UPDATE = StatementSpec('soul_bank_question_update', """
    UPDATE soul_questions SET category_id=%s,prompt=%s,fingerprint=%s,source=%s,active=%s,
        updated_at=CURRENT_TIMESTAMP WHERE id=%s
""")


def categories(db):
    return db.query_all(_CATEGORIES)


def active_in_category(db, category):
    return db.query_all(_ACTIVE, (category,))


def page(db, category, active, search, offset):
    params = (category,category,active,active,search,search)
    total = db.query_one(_COUNT,params)['total']
    offset=min(offset,((max(total,1)-1)//10)*10)
    return db.query_all(_PAGE,(*params,offset)),total,offset


def category(db, identifier):
    return db.query_one(_CATEGORY,(identifier,))


def category_name_used(db, name, identifier):
    return db.query_one(_CATEGORY_NAME_USED,(name,identifier)) is not None


def count_categories(db):
    return db.query_one(_CATEGORY_COUNT)['total']


def add_category(db, item, *, ignore=False):
    return db.execute(_CATEGORY_IMPORT if ignore else _CATEGORY_NEW,(item.id,item.name,item.active))


def update_category(db, item):
    return db.execute(_CATEGORY_UPDATE,(item.name,item.active,item.id))


def question(db, identifier):
    return db.query_one(_QUESTION,(identifier,))


def question_hash_used(db, fingerprint):
    return db.query_one(_QUESTION_HASH,(fingerprint,)) is not None


def add_question(db, item, fingerprint, source):
    db.execute(_QUESTION_INSERT,(item.id,item.category,item.prompt,fingerprint,source,item.active))


def update_question(db, item, fingerprint, source):
    return db.execute(_QUESTION_UPDATE,(item.category,item.prompt,fingerprint,source,item.active,item.id))

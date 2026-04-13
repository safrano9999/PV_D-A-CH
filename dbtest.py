from shared import get_merged_env, load_env

e = get_merged_env()
print("DB_PORT:", repr(e.get("DB_PORT")))
print("DB_BACKEND:", repr(e.get("DB_BACKEND")))

cfg = load_env()
print("load_env:", cfg)

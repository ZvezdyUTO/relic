import { request } from "../api.js";
import { catalog } from "./harness-routing.js";

export async function fetchEfforts(s, id, model) {
  s.effortRequests ||= new Map();
  const key = JSON.stringify([id, model]);
  if (!s.effortRequests.has(key)) {
    const path = "models/harnesses/" + encodeURIComponent(id) + "/efforts";
    const load = request(path, { scope: s, body: { model_id: model } }).then(({ efforts }) => {
      const cat = catalog(s.models, "acp:" + id);
      cat.efforts_by_model = { ...cat.efforts_by_model, [model]: efforts };
      return efforts;
    }).finally(() => s.effortRequests.delete(key));
    s.effortRequests.set(key, load);
  }
  return s.effortRequests.get(key);
}

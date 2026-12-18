// Adapted from maple-auction-mcp 0.8.1. See MAPLE_LICENSE.
async ({world, name, device}) => {
  if (location.origin !== "https://auction.maplestory.nexon.com") return {error:"login"};
  const worlds = {스카니아:0, 베라:1, 루나:3, 제니스:4, 크로아:5, 유니온:10,
    엘리시움:16, 이노시스:29, 레드:43, 오로라:44, 에오스:45, 핼리오스:46, 아케인:50, 노바:51};
  let stage = "입력", reason = "요청 확인";
  const previous = document.getElementById("minbot-auction-status");
  previous?.remove();
  async function api(path, body) {
    stage = body ? "매물 검색" : path === "accounts" ? "계정 조회" : "캐릭터 조회";
    reason = "네트워크 연결 실패";
    const headers = {"x-platform":"PC_WEB", "x-device-id":device,
      "x-client-version":"1.0.1", accept:"application/json"};
    if (body) headers["Content-Type"] = "application/json";
    const response = await fetch("https://api.mskr.nexon.com/v1/" + path, {
      method:body ? "POST" : "GET", headers, credentials:"include", redirect:"error",
      cache:"no-store", body:body ? JSON.stringify(body) : undefined,
      signal:AbortSignal.timeout(10000)
    });
    reason = "HTTP " + response.status;
    if (!response.ok) throw new Error(response.status === 401 ? "login" :
      response.status === 429 ? "limit" : "unavailable");
    reason += " · 응답 형식 확인";
    return response.json();
  }

  function options(value) {
    if (!Array.isArray(value?.entries)) return "";
    const lines = value.entries.map(e => e?.text).filter(Boolean).join(" / ");
    if (!lines) return "";
    const grade = typeof value.description === "string" && value.description.split(" : ").pop();
    return grade ? grade + " · " + lines : lines;
  }

  async function search(world, name) {
    if (!Object.hasOwn(worlds, world) || typeof name !== "string" || !name.trim() || name.length > 80)
      throw new Error("invalid");
    const worldId = worlds[world];
    const {accounts} = await api("accounts");
    if (!accounts?.length) throw new Error("login");
    let missingWorld = false;
    for (const {accountId} of accounts) {
      if (!/^[0-9]+$/.test(String(accountId))) continue;
      let data;
      try {
        data = await api("accounts/" + accountId + "/gameWorlds/" + worldId + "/characters");
      } catch (error) {
        if (reason !== "HTTP 404") throw error;
        missingWorld = true;
        continue;
      }
      const character = data.characters?.find(c => c.level >= 200);
      if (!character) continue;
      const result = await api("market/web/items/searches/tool-tip", {
        accountId, worldId, characterId:character.characterId, page:1, limit:10,
        sortType:"PRICE_PER_ITEM_ASC", saveRecentKeyword:false,
        filters:{keyword:name, exactMatch:true, myWorldOnly:true}
      });
      if (!Array.isArray(result.items)) throw new Error("unavailable");
      const items = result.items.filter(i => i.isMyWorld !== false && !i.tradeDate).map(i => {
        const u = i.toolTip?.upgradeInfo;
        return {name:i.itemName, price:Number(i.pricePerItem), stars:i.starforce,
          potential:options(u?.potential), additional:options(u?.additionalPotential),
          extra:options(u?.exOption), quantity:i.quantity};
      });
      return {items};
    }
    if (missingWorld) {
      reason = "HTTP 404";
      throw new Error("unavailable");
    }
    throw new Error("character");
  }

  try {
    return await search(world, name);
  } catch (error) {
    if (["login", "limit", "character"].includes(error.message)) return {error:error.message};
    if (error.name === "TimeoutError") reason = "시간 초과";
    const note = document.createElement("button");
    note.type = "button";
    note.id = "minbot-auction-status";
    note.textContent = "민봇 · " + stage + " · " + reason + "  ×";
    note.style.cssText = "position:fixed;top:12px;right:12px;z-index:2147483647;background:#192038;color:white;padding:14px;font:16px sans-serif;cursor:pointer";
    note.onclick = () => note.remove();
    document.body.append(note);
    return {error:"unavailable", stage, reason};
  }
}

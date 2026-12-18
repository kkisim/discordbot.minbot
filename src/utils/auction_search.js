// Adapted from maple-auction-mcp 0.8.1. See MAPLE_LICENSE.
async ({world, name, device}) => {
  if (location.origin !== "https://auction.maplestory.nexon.com") return {error:"login"};
  const worlds = {스카니아:0, 베라:1, 루나:3, 제니스:4, 크로아:5, 유니온:10,
    엘리시움:16, 이노시스:29, 레드:43, 오로라:44, 에오스:45, 핼리오스:46, 아케인:50, 노바:51};
  async function api(path, body) {
    const headers = {"x-platform":"PC_WEB", "x-device-id":device,
      "x-client-version":"1.0.1", accept:"application/json"};
    if (body) headers["Content-Type"] = "application/json";
    const response = await fetch("https://api.mskr.nexon.com/v1/" + path, {
      method:body ? "POST" : "GET", headers, credentials:"include", redirect:"error",
      cache:"no-store", body:body ? JSON.stringify(body) : undefined,
      signal:AbortSignal.timeout(10000)
    });
    if (!response.ok) throw new Error([401,403].includes(response.status) ? "login" :
      response.status === 429 ? "limit" : "unavailable");
    return response.json();
  }

  function options(value) {
    const lines = (value?.entries || []).map(e => e.text).filter(Boolean).join(" / ");
    if (!lines) return "";
    const grade = value.description?.split(" : ").pop();
    return grade ? grade + " · " + lines : lines;
  }

  async function search(world, name) {
    if (!Object.hasOwn(worlds, world) || typeof name !== "string" || !name.trim() || name.length > 80)
      throw new Error("invalid");
    const worldId = worlds[world];
    const {accounts} = await api("accounts");
    if (!accounts?.length) throw new Error("login");
    for (const {accountId} of accounts) {
      if (!/^[0-9]+$/.test(String(accountId))) continue;
      const data = await api("accounts/" + accountId + "/gameWorlds/" + worldId + "/characters");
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
    throw new Error("character");
  }

  try {
    return await search(world, name);
  } catch (error) {
    return {error: ["login", "limit", "character"].includes(error.message)
      ? error.message : "unavailable"};
  }
}

import { expect, test } from "@playwright/test";
import { IN } from "./paths";
import { addFromPalette, inPalette } from "./ui";

const TILE = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
  "base64",
);

test("nuage de points : dalle référencée avec son emprise, MNS calculé et affiché, valeur au pixel", async ({ page }) => {
  const tiles: { status: number; type: string }[] = [];
  await page.route(/\/\/(tile\.openstreetmap\.org|server\.arcgisonline\.com|data\.geopf\.fr)\//, (route) =>
    route.fulfill({ status: 200, contentType: "image/png", body: TILE }),
  );
  page.on("response", (r) => {
    if (r.url().includes("/tiles/raster/")) tiles.push({ status: r.status(), type: r.headers()["content-type"] ?? "" });
  });
  await page.goto("/#new");
  await page.getByLabel("Nom du flux").fill("Flux lidar");

  // les deux modificateurs sont dans leur catégorie de la palette
  const group = (await inPalette(page, "PointCloudReader")).locator("xpath=ancestor::details[1]");
  await expect(group.locator("summary")).toHaveText("Nuages de points");
  await expect(group.getByTestId("palette-PointCloudToRaster")).toHaveCount(1);

  await addFromPalette(page, "PointCloudReader");
  await page.getByLabel("Fichier", { exact: true }).fill(`${IN}/nuage.laz`);
  await addFromPalette(page, "PointCloudToRaster");
  await page.getByTestId("node-PointCloudReader_1").locator(".node-head").click();
  await page.getByRole("button", { name: "Brancher à un autre modificateur" }).click();
  await page.getByTestId("node-PointCloudToRaster_1").locator(".node-head").click();
  await page.getByRole("button", { name: /Lancer/ }).first().click();
  await expect(page.getByTestId("run-status")).toHaveText("done");

  // le lecteur : une ligne par fichier (nombre de points de l'en-tête), son emprise sur la carte
  await page.getByRole("tab", { name: "Données" }).click();
  await page.getByTestId("node-PointCloudReader_1").click();
  await expect(page.getByTestId("data-count")).toHaveText("1 entités");
  await expect(page.getByTestId("data-row").first()).toContainText("3600");
  await expect(page.getByTestId("map")).toHaveAttribute("data-features", /.+/);

  // le MNS : un raster comme les autres, en tuiles PNG ; au centre, le toit du bâtiment (162 m)
  await page.getByTestId("node-PointCloudToRaster_1").click();
  await expect(page.getByTestId("raster-controls")).toBeVisible();
  await expect.poll(() => tiles.length, { message: "tuiles raster" }).toBeGreaterThan(0);
  expect(tiles.filter((t) => !(t.status === 200 && t.type === "image/png"))).toEqual([]);
  const map = page.getByTestId("map");
  await expect(map).toHaveAttribute("data-features", /.+/);
  const box = (await map.boundingBox())!;
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
  const popup = page.locator(".feature-popup");
  await expect(popup).toContainText("Pixel : ligne");
  await expect(popup).toContainText("162");
});

import type { LoaderFunctionArgs } from "react-router";
import { proxyLandingPageMedia } from "../lib/landing-page-images.server";

export const loader = ({ request, params }: LoaderFunctionArgs) =>
  proxyLandingPageMedia("product", request, params.filename);

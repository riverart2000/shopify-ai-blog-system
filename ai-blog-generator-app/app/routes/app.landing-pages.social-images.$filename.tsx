import type { LoaderFunctionArgs } from "react-router";
import { proxyLandingPageMedia } from "../lib/landing-page-images.server";

export const loader = ({ request, params }: LoaderFunctionArgs) =>
  proxyLandingPageMedia("social", request, params.filename);

# UGC video ads

Finished ads from the oMLX Video Studio on this Mac, posted through the normal caption → approval → Postiz steps.

1. In the Video Studio, open a video and press **Send to Social Studio**. It writes `<id>.mp4` and `<id>.json`
   (product link, spoken words, offer notes) to `~/omlx-video/ads` (`UGC_ADS_DIR` changes the folder on both sides).
2. In the app, **Social → Create a post → UGC video ad** lists them and fills in the product and the brief.
3. The post gets its own copy of the video, so resending or editing the ad doesn't change posts already made.

The posts are marked as AI-made on networks that support it. Code: `services/social_engine/pipeline/ugc_ads.py`,
`test_social_engine_ugc_ads.py`, `app/routes/app.social.studio.tsx`.

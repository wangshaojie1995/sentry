import {useMemo} from 'react';
import {useQuery} from '@tanstack/react-query';

import {usePageFilters} from 'sentry/components/pageFilters/usePageFilters';
import type {ApiResponse} from 'sentry/utils/api/apiFetch';
import {DurationUnit} from 'sentry/utils/discover/fields';
import {DiscoverDatasets} from 'sentry/utils/discover/types';
import {useChartInterval} from 'sentry/utils/useChartInterval';
import {useDimensions} from 'sentry/utils/useDimensions';
import {useOrganization} from 'sentry/utils/useOrganization';
import type {HeatMapSeries} from 'sentry/views/dashboards/widgets/common/types';
import {HeatMap} from 'sentry/views/dashboards/widgets/heatMapWidget/plottables/heatMap';
import {calculateHeatMapBucketDimensions} from 'sentry/views/dashboards/widgets/heatMapWidget/utils/calculateHeatMapBucketDimensions';
import {mergeMetricUnit} from 'sentry/views/dashboards/widgets/heatMapWidget/utils/mergeMetricUnit';
import {heatMapApiOptions} from 'sentry/views/explore/hooks/heatMapApiOptions';
import type {SamplingMode} from 'sentry/views/explore/hooks/useProgressiveQuery';
import {dateTimeAsHeatMapWindow} from 'sentry/views/explore/metrics/hooks/partitionHeatMapWindows';
import {setExploreAttributeBounds} from 'sentry/views/explore/utils/setExploreAttributeBounds';
import {SpanFields} from 'sentry/views/insights/types';

import type {SpansHeatMapYAxis} from './spansHeatMap';
import type {HeatMapYBounds} from './useSpansHeatMapOutlierBound';

interface UseSpansHeatMapOptions {
  enabled: boolean;
  query: string;
  yAxis: SpansHeatMapYAxis | undefined;
  samplingMode?: SamplingMode;
  yBounds?: HeatMapYBounds;
}

/**
 * Fetches a spans heat map. The buckets depend on the size of the chart, so
 * nothing is fetched until the returned `ref` is attached to it.
 */
export function useSpansHeatMap({
  enabled,
  query,
  samplingMode,
  yAxis = SpanFields.SPAN_DURATION,
  yBounds,
}: UseSpansHeatMapOptions) {
  const organization = useOrganization();
  const {selection} = usePageFilters();
  const [, , intervalOptions] = useChartInterval();
  const {ref, width, height} = useDimensions();

  const bucketDimensions = calculateHeatMapBucketDimensions(
    selection,
    {width, height},
    intervalOptions.map(option => option.value)
  );

  const {data, error, isPending} = useQuery({
    ...heatMapApiOptions({
      dataset: DiscoverDatasets.SPANS,
      organization,
      selection,
      timeWindow: dateTimeAsHeatMapWindow(selection.datetime),
      yAxis,
      // The endpoint clamps values outside the bounds into the edge rows, so
      // filter them out instead or they pile up into a solid band.
      query: yBounds
        ? setExploreAttributeBounds(query, yAxis, yBounds.yMin, yBounds.yMax)
        : query,
      referrer: 'api.explore.spans-heatmap',
      interval: bucketDimensions?.interval,
      sampling: samplingMode,
      yBuckets: bucketDimensions?.yBuckets,
      yMin: yBounds?.yMin,
      yMax: yBounds?.yMax,
    }),
    select: selectWithMillisecondUnit,
    enabled,
  });

  const plottables = useMemo<[HeatMap] | null>(
    () => (data ? [new HeatMap(data)] : null),
    [data]
  );

  return {ref, interval: bucketDimensions?.interval, plottables, error, isPending};
}

// We don't return a unit right now, the only selectable columns are currently in millis.
function selectWithMillisecondUnit(response: ApiResponse<HeatMapSeries>) {
  return mergeMetricUnit(response.json, DurationUnit.MILLISECOND);
}

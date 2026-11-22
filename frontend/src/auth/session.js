/** Remove private cached data, including requests that are still in flight. */
export function clearPrivateQueries(queryClient) {
  queryClient.cancelQueries()
  queryClient.clear()
}
